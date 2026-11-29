"""Deterministic conflict detection between findings and computed facts.

Architecture placement: input to the "Semantic Adjudicator (conditional LLM)". The
Adjudicator runs only when one of these detectors fires; clear-cut findings bypass it.

    COMPUTED_FACT          a finding contradicts spec_check / coverage_check results for
                           the very fields it cites
    DISQUALIFIED_EVIDENCE  a PASS relies on a subject that a prerequisite capability's
                           finding has failed (e.g. a report found inapplicable)
    REVISED_FINDING        a follow-up changed a determined status (raised by the manager)

Conflict IDs derive from the finding examined, so re-running detection never raises the
same conflict twice. Findings already issued by the Adjudicator are not re-examined.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from roboguard.capabilities import CapabilityRegistry
from roboguard.contracts import Finding, Status
from roboguard.evidence.subjects import Subject
from roboguard.policy import PolicyPack
from roboguard.tools.case_checks import coverage_check, spec_check
from roboguard.workflow.state import Conflict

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
    registry: CapabilityRegistry,
    content: dict,
    readable_reports: set[str],
) -> list[Conflict]:
    spec_rows = spec_check(content)
    cov_rows = coverage_check(content, readable_reports)
    out: list[Conflict] = []
    for f in findings:
        if f.agent == ADJUDICATOR or f.status not in (Status.PASS, Status.FAIL):
            continue
        family = registry.traits(pack.rules[f.rule_id].capability).computed_check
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
        if contradicts:
            out.append(
                Conflict(
                    conflict_id=f"computed:{f.finding_id}",
                    kind="COMPUTED_FACT",
                    rule_id=f.rule_id,
                    subject_id=f.subject_id,
                    finding_id=f.finding_id,
                    facts=tuple(facts),
                )
            )
    return out


def disqualified_evidence_conflicts(
    findings: Sequence[Finding],
    *,
    pack: PolicyPack,
    registry: CapabilityRegistry,
    catalog: Sequence[Subject],
) -> list[Conflict]:
    pointers = {s.subject_id: s.pointer for s in catalog}
    out: list[Conflict] = []
    for f in findings:
        if f.agent == ADJUDICATOR or f.status is not Status.PASS:
            continue
        prereqs = registry.traits(pack.rules[f.rule_id].capability).prerequisites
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
