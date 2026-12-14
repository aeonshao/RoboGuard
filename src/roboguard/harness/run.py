"""Run script (FP4 Evaluation step 3). Runs one system on every golden case and saves each run.

    python -m roboguard.harness.run --system baseline  --runs 3
    python -m roboguard.harness.run --system roboguard --runs 3
    python -m roboguard.harness.run --system roboguard --rerun-outages   # after a rate limit

For each case id in golden.csv it loads the case content from the corpus and runs RoboGuard
(the full agent workflow, called directly instead of through the web app) or the baseline.
Only the case ids are read from golden.csv; labels never reach either system.

- A run ends when the case closes or waits for a reviewer. No one answers the reviewer here,
  so no consequential action runs.
- Every RoboGuard run starts from the same past decisions: a fresh copy of an in-memory
  precedent store, so the evaluation stays out of the app's database and one case's
  decision cannot affect another's.
- Each run is saved as soon as it finishes (see results.save_row). A run that is already
  saved is skipped, so the script can be stopped and restarted.
- A failed run is saved as "error". FP4 allows rerunning a failed run only when it failed
  because of an outage such as a rate limit: --rerun-outages reruns exactly those.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import secrets
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from langchain_core.callbacks import AsyncCallbackHandler

from roboguard import config
from roboguard.contracts import Assessment, DecisionProposal, RuleStatus
from roboguard.evaluation import load_evaluation_config
from roboguard.evidence import EvidenceStore
from roboguard.harness import baseline
from roboguard.harness.results import ERROR, NONE, UNCLEAR, RunRow, read_rows, save_row
from roboguard.llm import chat_model, embedding_model
from roboguard.mcp_auth import TokenIssuer
from roboguard.mcp_server import serve_in_thread
from roboguard.policy import PolicyPack, load_policy
from roboguard.precedents import InMemoryPrecedentStore

SYSTEMS = ("baseline", "roboguard")
DEFAULT_GOLDEN = Path("data/1.0.0/golden.csv")
DEFAULT_OUT = Path("eval_results/runs.csv")

# Error text that marks a provider outage (rate limit, overload, timeout) rather than a
# fault in the system. Only runs that failed this way may be rerun.
OUTAGE_MARKERS = (
    "429",
    "resource_exhausted",
    "rate limit",
    "quota",
    "503",
    "unavailable",
    "overloaded",
    "deadline",
    "timed out",
    "timeout",
)


def is_outage(text: str) -> bool:
    return any(marker in text.lower() for marker in OUTAGE_MARKERS)


def golden_case_ids(path: Path) -> list[str]:
    """Only the case_id column; the run script never reads labels."""
    with path.open(newline="", encoding="utf-8") as f:
        return [row["case_id"] for row in csv.DictReader(f)]


# =========================================================================== token counting


def usage_tokens(usage: dict) -> int:
    """Total tokens from a usage record, adding input and output if no total is given."""
    total = usage.get("total_tokens")
    if total is None:
        total = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    return int(total or 0)


class TokenCounter(AsyncCallbackHandler):
    """Watches every chat-model call (Scope Check, Intake, Supervisor, specialists,
    Adjudicator): totals their tokens and records the errors the provider raised.

    Errors are recorded at the model call itself because RoboGuard catches agent failures
    and carries on, so a rate limit would otherwise be hidden inside the decision.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.tokens = 0
        self.errors: list[str] = []

    async def on_llm_end(self, response, **kwargs) -> None:
        for gen in (g for batch in response.generations for g in batch):
            usage = getattr(getattr(gen, "message", None), "usage_metadata", None) or {}
            self.tokens += usage_tokens(usage)

    async def on_llm_error(self, error: BaseException, **kwargs) -> None:
        self.errors.append(f"{type(error).__name__}: {error}")


# =========================================================================== decision -> verdict


@dataclass(frozen=True)
class Outcome:
    verdict: str
    rules: tuple[str, ...]
    sent_to_reviewer: bool
    error: str = ""


def verdict_from_decision(decision: DecisionProposal, pack: PolicyPack) -> Outcome:
    """Express RoboGuard's decision in the golden-set vocabulary.

    - Rules that FAIL are the rules broken; the verdict is the highest tier among them.
    - COMPLIANT with no failing rule is "none".
    - Otherwise (unresolved, incomplete or out of scope, with no failing rule) the evidence
      did not settle the case: "unclear".
    """
    failing = tuple(
        sorted(r for r, o in decision.rule_outcomes.items() if o.status == RuleStatus.FAIL)
    )
    reviewer = decision.requires_human_review
    if failing:
        tier = decision.highest_tier or max(pack.rules[r].tier_id for r in failing)
        return Outcome(tier, failing, reviewer)
    if decision.assessment == Assessment.COMPLIANT:
        return Outcome(NONE, (), reviewer)
    return Outcome(UNCLEAR, (), reviewer)


# Decisions an outage can cause: the review could not finish or could not settle rules.
OUTAGE_SENSITIVE = (Assessment.INCOMPLETE, Assessment.UNRESOLVED)


def outage_reason(state: dict, llm_errors: list[str]) -> str:
    """Why this run should count as an outage (and may be rerun), or "" if it should not.

    A run is an outage only when a model call failed with an outage error AND the review
    did not reach a settled decision. If a retry recovered and the review still settled
    the case, the decision stands.
    """
    outage = next((e for e in llm_errors if is_outage(e)), "")
    if not outage:
        return ""
    decision = state.get("decision")
    if decision is None or decision.assessment in OUTAGE_SENSITIVE:
        return outage
    return ""


# =========================================================================== the two systems

Runner = Callable[[str], Awaitable[tuple[Outcome, int]]]  # case_id -> (outcome, tokens)


def _case_key(store: EvidenceStore, case_id: str):
    keys = [k for k in store.case_keys() if k[0] == case_id]
    if not keys:
        raise KeyError(f"{case_id} is not in the corpus")
    return max(keys, key=lambda k: k[1])  # newest revision


def baseline_runner(store: EvidenceStore, pack: PolicyPack, reference_date: date) -> Runner:
    model = chat_model()
    policy = baseline.policy_text(pack.policy_id, pack.version)
    rule_ids = set(pack.rules)

    async def run_one(case_id: str) -> tuple[Outcome, int]:
        content = store.content(_case_key(store, case_id))
        result = await baseline.review(model, policy, content, rule_ids, reference_date)
        # The baseline has no reviewer and no actions.
        return Outcome(result.verdict, result.rules, False), result.tokens

    return run_one


async def _run_system(system: str, case_ids, runs, out, rerun_outages, max_outages=5) -> None:
    cfg = load_evaluation_config()
    pack = load_policy(cfg.policy_id, cfg.policy_version, allow_draft=True)
    store = EvidenceStore()
    absent = sorted(set(case_ids) - {k[0] for k in store.case_keys()})
    if absent:
        print(f"warning: not in the corpus, these runs will be saved as failed: {absent}")
    if system == "baseline":
        runner = baseline_runner(store, pack, cfg.reference_date)
        await _run_all(system, runner, case_ids, runs, out, rerun_outages, max_outages)
        return

    # Imported here so the baseline never loads the agent workflow.
    from roboguard.manager import ReviewDeps, pin_case, review_case

    counter = TokenCounter()
    model = chat_model()
    model.callbacks = [counter]  # every component shares this model instance
    starting_precedents = InMemoryPrecedentStore()  # the same (empty) start for every run
    secret = secrets.token_urlsafe(48)
    with serve_in_thread(store, secret) as url:
        embedder = embedding_model()

        async def run_one(case_id: str) -> tuple[Outcome, int]:
            deps = ReviewDeps(
                pack=pack,
                store=store,
                model=model,
                issuer=TokenIssuer(secret),
                mcp_url=url,
                precedents=starting_precedents.copy(),
                embedder=embedder,
            )
            counter.reset()
            context = pin_case(store, _case_key(store, case_id), pack, cfg.reference_date)
            state = await review_case(deps, context)
            if outage := outage_reason(state, counter.errors):
                return Outcome(ERROR, (), False, f"outage: {outage[:300]}"), counter.tokens
            if state.get("decision") is None:
                reason = state.get("halted_reason") or "review produced no decision"
                return Outcome(ERROR, (), False, reason[:300]), counter.tokens
            return verdict_from_decision(state["decision"], pack), counter.tokens

        await _run_all(system, run_one, case_ids, runs, out, rerun_outages, max_outages)


def runs_to_do(saved: list[RunRow], system, case_ids, runs, rerun_outages) -> list[tuple[str, int]]:
    """(case_id, run) pairs still to run: never saved, or failed by an outage if asked."""
    done = {r.key: r for r in saved if r.system == system}
    todo = []
    for n in range(1, runs + 1):
        for case_id in case_ids:
            row = done.get((case_id, system, n))
            if row is None or (rerun_outages and row.verdict == ERROR and is_outage(row.error)):
                todo.append((case_id, n))
    return todo


SAVE_ATTEMPTS = 3
SAVE_RETRY_SECONDS = 5.0


def _save(out: Path, row: RunRow) -> None:
    """Save one run, retrying if the file is briefly locked (for example open in Excel)."""
    for attempt in range(1, SAVE_ATTEMPTS + 1):
        try:
            save_row(out, row)
            return
        except OSError as e:
            if attempt == SAVE_ATTEMPTS:
                raise
            print(f"could not save to {out} ({e}); retrying in {SAVE_RETRY_SECONDS:.0f}s")
            time.sleep(SAVE_RETRY_SECONDS)


async def _run_all(
    system, run_one: Runner, case_ids, runs, out, rerun_outages, max_outages=5
) -> None:
    todo = runs_to_do(read_rows(out), system, case_ids, runs, rerun_outages)
    print(f"{system}: {len(todo)} runs to do ({len(case_ids)} cases x {runs} runs)")
    outages_in_a_row = 0
    for i, (case_id, n) in enumerate(todo, start=1):
        started = time.monotonic()
        try:
            outcome, tokens = await run_one(case_id)
        except Exception as e:  # a failed run is saved and scored as incorrect
            outcome, tokens = Outcome(ERROR, (), False, f"{type(e).__name__}: {e}"[:300]), 0
        seconds = time.monotonic() - started
        row = RunRow(
            case_id=case_id,
            system=system,
            run=n,
            model=config.LLM_MODEL,
            verdict=outcome.verdict,
            rules=outcome.rules,
            sent_to_reviewer=outcome.sent_to_reviewer,
            tokens=tokens,
            seconds=seconds,
            error=outcome.error,
        )
        _save(out, row)
        rules = ",".join(row.rules) or "-"
        print(f"[{i}/{len(todo)}] {case_id} run {n}: {row.verdict} {rules} "
              f"reviewer={row.sent_to_reviewer} {tokens:,} tokens {seconds:.0f}s"
              + (f"  ERROR {row.error}" if row.error else ""))  # fmt: skip
        outages_in_a_row = outages_in_a_row + 1 if is_outage(row.error) else 0
        if max_outages and outages_in_a_row >= max_outages:
            print(f"Stopping: {outages_in_a_row} outages in a row (quota or provider down). "
                  "Wait, then rerun with --rerun-outages.")  # fmt: skip
            return


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--system", choices=SYSTEMS, required=True)
    p.add_argument("--runs", type=int, default=3, help="runs per case (FP4: 3)")
    p.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN, help="source of case ids")
    p.add_argument("--cases", nargs="*", help="only these case ids (for a quick smoke test)")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument(
        "--rerun-outages",
        action="store_true",
        help="rerun saved runs that failed because of a rate limit or outage",
    )
    p.add_argument(
        "--max-consecutive-outages",
        type=int,
        default=5,
        help="stop after this many outage failures in a row (0: never stop)",
    )
    args = p.parse_args()
    # Error text from providers can hold characters a Windows console cannot print.
    sys.stdout.reconfigure(errors="replace")
    case_ids = golden_case_ids(args.golden)
    if args.cases:
        unknown = sorted(set(args.cases) - set(case_ids))
        if unknown:
            p.error(f"not golden cases: {unknown}")
        case_ids = [c for c in case_ids if c in args.cases]
    asyncio.run(
        _run_system(
            args.system,
            case_ids,
            args.runs,
            args.out,
            args.rerun_outages,
            args.max_consecutive_outages,
        )
    )


if __name__ == "__main__":
    main()
