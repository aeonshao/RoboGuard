"""Dev harness: run one specialist on one dataset case and print its findings.

    python -m roboguard.evaluation.run_specialist case-001 intake
    python -m roboguard.evaluation.run_specialist case-104 envelope \
        --capability validation_coverage_verification

Starts an in-process MCP server with a throwaway secret, pins the case to the dataset's
frozen reference date, and runs a single task covering all of the specialist's rules for
the chosen capability. Not part of the review system.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets

from roboguard.contracts import CaseContext, InvestigationTask
from roboguard.evaluation.dataset import load_evaluation_config
from roboguard.evidence.store import EvidenceStore
from roboguard.evidence.subjects import enumerate_subjects
from roboguard.llm import chat_model
from roboguard.mcp.app import serve_in_thread
from roboguard.mcp.credentials import TokenIssuer
from roboguard.policy import PolicyRegistry
from roboguard.specialists.catalog import SPECIALISTS
from roboguard.specialists.runner import run_specialist


async def _run(case_id: str, name: str, capability: str | None) -> None:
    cfg = load_evaluation_config()
    pack = PolicyRegistry().load(cfg.policy_id, cfg.policy_version, allow_draft=True)
    spec = next(s for s in SPECIALISTS if s.name == name)
    capability = capability or sorted(spec.capabilities)[0]
    store = EvidenceStore()
    key = next(k for k in store.case_keys() if k[0] == case_id)
    case = store.case(key)
    context = CaseContext(
        case_id=case.case_id,
        revision=case.revision,
        policy_id=pack.policy_id,
        policy_version=pack.version,
        policy_profile=pack.profile,
        policy_sha256=pack.sha256,
        reference_date=cfg.reference_date,
        evidence_snapshot_id=case.snapshot_id,
    )
    task = InvestigationTask(
        task_id=f"dev-{name}",
        capability=capability,
        rule_ids=tuple(r.rule_id for r in pack.rules_for_capability(capability)),
        question=f"Evaluate the assigned rules for this case ({capability}).",
    )
    secret = secrets.token_urlsafe(48)
    with serve_in_thread(store, secret) as url:
        run = await run_specialist(
            spec,
            task,
            context,
            pack,
            catalog=enumerate_subjects(store.content(key)),
            model=chat_model(),
            issuer=TokenIssuer(secret),
            mcp_url=url,
        )
    print(
        f"{run.specialist} on {case_id}: {run.model_calls} model calls, {run.tool_calls} tool calls"
    )
    if run.error:
        print("ERROR:", run.error)
    for m in run.manifest:
        print(f"  manifest {m.rule_id}: {m.applicability} {m.subject_ids}")
    for f in run.findings:
        print(f"  {f.rule_id} {f.subject_id}: {f.status.value} | {f.rationale[:140]}")
        for e in f.evidence:
            print(f"      {e.artifact} {e.locator}")
    for r in run.rejected:
        print(f"  REJECTED {r.rule_id} {r.subject_id}: {r.reason}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("case_id")
    p.add_argument("specialist", choices=[s.name for s in SPECIALISTS])
    p.add_argument("--capability")
    args = p.parse_args()
    asyncio.run(_run(args.case_id, args.specialist, args.capability))


if __name__ == "__main__":
    main()
