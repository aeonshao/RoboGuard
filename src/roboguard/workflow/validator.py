"""Finding validator: structural acceptance of specialist output. Deterministic.

Architecture placement: "Finding validator (deterministic)". Every finding passes here
before the Workflow manager merges it. A rejected finding leaves its obligation open, so
it is retried or ends the run as incomplete; it is never silently dropped into a decision.

Checks: pinned policy/case/revision, task and agent identity, assigned rule and requested
subject, every evidence reference resolving to an existing field in the stored evidence,
and absence claims citing only complete scopes the task's tool calls returned or
submission fields that exist. Structural validity does not prove semantic correctness;
computed-fact contradictions are raised as conflicts (workflow.conflicts), not rejections.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable

from roboguard.contracts import CaseContext, EvidenceRef, Finding, InvestigationTask
from roboguard.evidence.pointer import resolve
from roboguard.evidence.store import CaseKey, EvidenceStore
from roboguard.specialists.mcp_tools import ToolObservation
from roboguard.specialists.runner import Rejection

SUBMISSION = "submission"


def reference_resolves(store: EvidenceStore, key: CaseKey, ref: EvidenceRef) -> bool:
    """True if `ref` points at an existing field of evidence available to this case."""
    if ref.artifact == SUBMISSION:
        return resolve(store.case(key).raw, ref.locator)[0]
    for record in store.supplemental(key):
        if record.get("artifact_id") == ref.artifact:
            return resolve(record, ref.locator)[0]
    for record in store.external():
        if record.get("source_id") == ref.artifact:
            return resolve(record, ref.locator)[0]
    return False


def _submission_field(store: EvidenceStore, key: CaseKey, entry: str) -> bool:
    return entry.startswith("/content") and resolve(store.case(key).raw, entry)[0]


def complete_scopes(observations: Iterable[ToolObservation]) -> set[str]:
    return {o.scope for o in observations if o.scope_complete and o.scope}


def validate_findings(
    findings: Iterable[Finding],
    *,
    task: InvestigationTask,
    agent: str,
    context: CaseContext,
    store: EvidenceStore,
    catalog_ids: Collection[str],
    expected_pairs: Collection[tuple[str, str]] | None,
    inspected: Collection[str],
) -> tuple[list[Finding], list[Rejection]]:
    """Split findings into accepted and rejected. `inspected` is the set of complete
    scopes the task's tool calls returned; `expected_pairs` None means any catalog
    subject is acceptable for the task's rules."""
    key = (context.case_id, context.revision)
    pins = (context.policy_id, context.policy_version, context.case_id, context.revision)
    accepted: list[Finding] = []
    rejected: list[Rejection] = []
    for f in findings:
        reason = None
        if (f.policy_id, f.policy_version, f.case_id, f.revision) != pins:
            reason = "pinned to a different policy or case"
        elif f.task_id != task.task_id or f.agent != agent:
            reason = "task or agent identity does not match the dispatched task"
        elif f.rule_id not in task.rule_ids:
            reason = "rule not assigned to the task"
        elif f.subject_id not in catalog_ids:
            reason = "subject not in catalog"
        elif expected_pairs is not None and (f.rule_id, f.subject_id) not in expected_pairs:
            reason = "pair not requested"
        elif bad := [r for r in f.evidence if not reference_resolves(store, key, r)]:
            reason = f"evidence does not resolve: {bad[0].artifact} {bad[0].locator}"
        elif missing := [
            s
            for s in f.inspected_scope
            if s not in inspected and not _submission_field(store, key, s)
        ]:
            reason = (
                "inspected_scope entry is neither a complete scope returned to this task nor a "
                f"submission field: {missing[0]}"
            )
        if reason:
            rejected.append(Rejection(rule_id=f.rule_id, subject_id=f.subject_id, reason=reason))
        else:
            accepted.append(f)
    return accepted, rejected
