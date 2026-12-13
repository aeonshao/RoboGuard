"""Evaluation-only tooling. No runtime module imports this file.

Loads labels and the evaluation config, and runs full reviews on dataset cases from the
command line for comparison with labels:

    python -m roboguard.evaluation case-001 case-071 --out runs/dev
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import time
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from roboguard import config
from roboguard.contracts import Status
from roboguard.evidence import EvidenceStore
from roboguard.llm import chat_model
from roboguard.manager import ReviewDeps, pin_case, review_case
from roboguard.mcp_auth import TokenIssuer
from roboguard.mcp_server import serve_in_thread
from roboguard.policy import load_policy

# =========================================================================== evaluation-only data

EVALUATION_CONFIG_FILE = "evaluation_config.json"
LABELS_FILE = "labels.jsonl"
MANIFEST_FILE = "case_manifest.jsonl"


class _Record(BaseModel):
    # Labels carry more detail than the harness reads today (annotations, pointers);
    # keep it so later scoring can use it without a schema change.
    model_config = ConfigDict(frozen=True, extra="allow")


class EvaluationConfig(_Record):
    """Trusted run configuration that pins a benchmark run."""

    policy_id: str
    policy_version: str
    profile: str
    reference_date: date
    evidence_snapshot_id: str
    mode: str
    golden_ids: list[str]


class CaseLabels(_Record):
    """Expected outcome for one case revision (rule-level, not subject-level)."""

    case_id: str
    revision: int
    policy_version: str
    review_status: str
    assessment_status: str
    highest_confirmed_tier: str | None
    primary_action: str
    requires_human_review: bool
    rule_statuses: dict[str, Status]
    submission_sha256: str


class CaseManifest(_Record):
    """Generation and split provenance for one case."""

    case_id: str
    split: str
    ambiguous: bool
    injection: bool
    seeded_violation: bool


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]


def load_evaluation_config(dataset_dir: Path | None = None) -> EvaluationConfig:
    path = (dataset_dir or config.dataset_dir()) / EVALUATION_CONFIG_FILE
    return EvaluationConfig.model_validate_json(path.read_text(encoding="utf-8"))


def load_labels(dataset_dir: Path | None = None) -> dict[str, CaseLabels]:
    rows = _jsonl((dataset_dir or config.dataset_dir()) / LABELS_FILE)
    return {r["case_id"]: CaseLabels.model_validate(r) for r in rows}


def load_manifest(dataset_dir: Path | None = None) -> dict[str, CaseManifest]:
    rows = _jsonl((dataset_dir or config.dataset_dir()) / MANIFEST_FILE)
    return {r["case_id"]: CaseManifest.model_validate(r) for r in rows}


# ==================================================================================== dev harness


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
    pack = load_policy(cfg.policy_id, cfg.policy_version, allow_draft=True)
    labels = load_labels()
    store = EvidenceStore()
    secret = secrets.token_urlsafe(48)
    with serve_in_thread(store, secret) as url:
        deps = ReviewDeps(
            pack=pack,
            store=store,
            model=chat_model(),
            issuer=TokenIssuer(secret),
            mcp_url=url,
        )
        planning = []
        for case_id in case_ids:
            key = next(k for k in store.case_keys() if k[0] == case_id)
            started = time.monotonic()
            state = await review_case(deps, pin_case(store, key, pack, cfg.reference_date))
            _report(case_id, state, labels.get(case_id), time.monotonic() - started)
            planning += state.get("planning", [])
            if out:
                out.mkdir(parents=True, exist_ok=True)
                _dump(out / f"{case_id}.json", state)
        _report_planning(planning)


def _report_planning(stats) -> None:
    """Supervisor reliability over all runs: how much required work the manager filled in."""
    required = sum(p.required for p in stats)
    if not required:
        return
    backfilled = sum(p.backfilled for p in stats)
    print(
        f"\n===== Supervisor plans: {len(stats)} rounds, {required} required items, "
        f"{backfilled} backfilled by the manager ({backfilled / required:.0%}), "
        f"{sum(p.invalid_ids for p in stats)} invalid IDs, "
        f"{sum(p.repaired for p in stats)} repaired outputs, "
        f"{sum(p.failed for p in stats)} failures"
    )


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
