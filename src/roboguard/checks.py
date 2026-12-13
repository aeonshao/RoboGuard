"""Deterministic checks on specialist output.

Finding validator: rejects findings with wrong pins or identity, unassigned rules or
subjects, citations that do not resolve, or absence claims without an inspected scope.
Conflict detection: flags findings that contradict computed facts or rely on evidence a
prerequisite finding disqualified; only these go to the Adjudicator.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence

from roboguard.contracts import CaseContext, EvidenceRef, Finding, InvestigationTask, Status
from roboguard.evidence import CaseKey, EvidenceStore, Subject, resolve
from roboguard.policy import PolicyPack
from roboguard.runner import Rejection, ToolObservation
from roboguard.specialists import traits
from roboguard.state import Conflict
from roboguard.tools import coverage_check, spec_check

# ============================================================================== finding validator

SUBMISSION = "submission"


def reference_resolves(store: EvidenceStore, key: CaseKey, ref: EvidenceRef) -> bool:
    """True if `ref` points at an existing field of evidence available to this case."""
    return store.resolve(key, ref.artifact, ref.locator)[0]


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


# ============================================================================= conflict detection

ADJUDICATOR = "adjudicator"
_SUBMISSION = "submission"


def _related(a: str, b: str) -> bool:
    """Same field, or one pointer contains the other."""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _cited(f: Finding) -> list[str]:
    return [r.locator for r in f.evidence if r.artifact == _SUBMISSION]


def _spec_fact(r) -> str:
    fact = (
        f"spec_check {r.subject} {r.parameter}: proposed {r.proposed} vs limit {r.limit} "
        f"({r.relation}) -> {r.result}"
    )
    if r.declared_exclusion_pointer:
        fact += f"; exclusion declared at {r.declared_exclusion_pointer}"
    return fact


def computed_fact_conflicts(
    findings: Iterable[Finding],
    *,
    pack: PolicyPack,
    content: dict,
    readable_reports: set[str],
) -> list[Conflict]:
    spec_rows = spec_check(content)
    cov_rows = coverage_check(content, readable_reports)
    out: list[Conflict] = []
    for f in findings:
        if f.agent == ADJUDICATOR or f.status not in (Status.PASS, Status.FAIL):
            continue
        family = traits(pack.rules[f.rule_id].capability).computed_check
        cited = _cited(f)
        facts: list[str] = []
        contradicts = False
        if family == "spec":
            rows = [r for r in spec_rows if any(_related(p, r.proposed_pointer) for p in cited)]
            if not rows:
                continue
            outside = [
                r for r in rows if r.result == "OUTSIDE" and not r.declared_exclusion_pointer
            ]
            contradicts = (f.status is Status.PASS and bool(outside)) or (
                f.status is Status.FAIL and all(r.result == "WITHIN" for r in rows)
            )
            facts = [_spec_fact(r) for r in rows]
            located = [(r.proposed_pointer, r.proposed) for r in rows]
            located += [(r.limit_pointer, r.limit) for r in rows]
        elif family == "coverage":
            rows = [r for r in cov_rows if any(_related(p, r.proposed_pointer) for p in cited)]
            if not rows:
                continue
            covered = any(r.result == "COVERED" for r in rows)
            contradicts = (
                f.status is Status.PASS
                and not covered
                and any(r.result in ("NOT_COVERED", "NOT_DOCUMENTED") for r in rows)
            ) or (f.status is Status.FAIL and covered)
            facts = [
                f"coverage_check {r.artifact_id} {r.parameter}: declared {r.proposed} vs "
                f"documented {r.documented} -> {r.result}"
                for r in rows
            ]
            located = [(r.proposed_pointer, r.proposed) for r in rows]
            located += [(r.documented_pointer, r.documented) for r in rows]
        if contradicts:
            out.append(
                Conflict(
                    conflict_id=f"computed:{f.finding_id}",
                    kind="COMPUTED_FACT",
                    rule_id=f.rule_id,
                    subject_id=f.subject_id,
                    finding_id=f.finding_id,
                    facts=tuple(facts),
                    implied_status=Status.FAIL if f.status is Status.PASS else Status.PASS,
                    fact_refs=tuple(
                        dict.fromkeys(
                            EvidenceRef(artifact=_SUBMISSION, locator=p)
                            for p, value in located
                            if value is not None  # only fields that exist
                        )
                    ),
                )
            )
    return out


def disqualified_evidence_conflicts(
    findings: Sequence[Finding],
    *,
    pack: PolicyPack,
    catalog: Sequence[Subject],
) -> list[Conflict]:
    pointers = {s.subject_id: s.pointer for s in catalog}
    out: list[Conflict] = []
    for f in findings:
        if f.agent == ADJUDICATOR or f.status is not Status.PASS:
            continue
        prereqs = traits(pack.rules[f.rule_id].capability).prerequisites
        failed = [
            g
            for g in findings
            if g.status is Status.FAIL
            and pack.rules[g.rule_id].capability in prereqs
            and (ptr := pointers.get(g.subject_id))
            and any(_related(p, ptr) for p in _cited(f))
        ]
        if failed:
            out.append(
                Conflict(
                    conflict_id=f"disqualified:{f.finding_id}",
                    kind="DISQUALIFIED_EVIDENCE",
                    rule_id=f.rule_id,
                    subject_id=f.subject_id,
                    finding_id=f.finding_id,
                    related_finding_ids=tuple(g.finding_id for g in failed),
                    facts=tuple(
                        f"{g.rule_id} {g.subject_id} is FAIL; this finding cites evidence "
                        f"inside {pointers[g.subject_id]}"
                        for g in failed
                    ),
                )
            )
    return out
