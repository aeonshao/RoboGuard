"""Dev harness: run the full review workflow on dataset cases and compare with labels.

    python -m roboguard.evaluation.run_case case-001 case-111

Starts an in-process MCP server with a throwaway secret, pins each case to the dataset's
frozen reference date, runs the LangGraph review, and prints the trajectory, rule
outcomes and decision next to the provisional labels. Not part of the review system.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import time
from pathlib import Path

from roboguard.capabilities import CapabilityRegistry
from roboguard.evaluation.dataset import load_evaluation_config, load_labels
from roboguard.evidence.store import EvidenceStore
from roboguard.llm import chat_model
from roboguard.mcp.app import serve_in_thread
from roboguard.mcp.credentials import TokenIssuer
from roboguard.policy import PolicyRegistry
from roboguard.workflow.manager import ReviewDeps, pin_case, review_case


def _dump(path: Path, state) -> None:
    """Full run record for diagnosis: manifest, every finding, every task with rejections."""
    record = {
        k: [v.model_dump(mode="json") for v in state[k]]
        for k in ("manifest", "obligations", "tasks", "trajectory")
    }
    record["findings"] = {k: f.model_dump(mode="json") for k, f in state["findings"].items()}
    record["current"] = state["current"]
    record["decision"] = state["decision"].model_dump(mode="json")
    path.write_text(json.dumps(record, indent=1))


async def _run(case_ids: list[str], out: Path | None) -> None:
    cfg = load_evaluation_config()
    pack = PolicyRegistry().load(cfg.policy_id, cfg.policy_version, allow_draft=True)
    labels = load_labels()
    store = EvidenceStore()
    secret = secrets.token_urlsafe(48)
    with serve_in_thread(store, secret) as url:
        deps = ReviewDeps(
            pack=pack,
            registry=CapabilityRegistry(),
            store=store,
            model=chat_model(),
            issuer=TokenIssuer(secret),
            mcp_url=url,
        )
        for case_id in case_ids:
            key = next(k for k in store.case_keys() if k[0] == case_id)
            started = time.monotonic()
            state = await review_case(deps, pin_case(store, key, pack, cfg.reference_date))
            _report(case_id, state, labels.get(case_id), time.monotonic() - started)
            if out:
                out.mkdir(parents=True, exist_ok=True)
                _dump(out / f"{case_id}.json", state)


def _report(case_id, state, label, seconds) -> None:
    d = state["decision"]
    tasks = state["tasks"]
    model_calls = sum(t.model_calls for t in tasks)
    tool_calls = sum(t.tool_calls for t in tasks)
    print(
        f"\n===== {case_id}  ({seconds / 60:.1f} min, {len(tasks)} tasks, "
        f"{model_calls} model calls, {tool_calls} tool calls)"
    )
    for e in state["trajectory"]:
        print(
            f"  [r{e.round}] {e.actor}: {e.action}" + (f" | {e.detail[:160]}" if e.detail else "")
        )
    print("  rule outcomes (got / label):")
    for rid, o in d.rule_outcomes.items():
        want = label.rule_statuses.get(rid) if label else None
        mark = "" if want is None or o.status.value == want.value else "   <-- differs"
        print(f"    {rid}: {o.status.value:15} / {want.value if want else '-':15}{mark}")
    got = (d.assessment.value, d.highest_tier, d.primary_action, d.requires_human_review)
    print(f"  decision: {got}")
    if label:
        want = (
            label.assessment_status,
            label.highest_confirmed_tier,
            label.primary_action,
            label.requires_human_review,
        )
        print(f"  label:    {want}  {'MATCH' if got == want else 'DIFFERS'}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("case_ids", nargs="+")
    p.add_argument("--out", type=Path, help="directory for full JSON run records")
    args = p.parse_args()
    asyncio.run(_run(args.case_ids, args.out))


if __name__ == "__main__":
    main()
