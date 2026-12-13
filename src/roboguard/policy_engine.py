"""Policy Engine: maps validated findings to a case disposition. Deterministic.

Architecture placement: "Policy Engine (deterministic)". Called by the Workflow manager
at finalization and again by the Action Service before any consequential action; both
calls must yield the same digest. No model output can override its result.

Past decisions retrieved for the case (precedents) are an input too. A reviewer precedent
whose outcome differs from the computed one adds a reason for human review. Precedents
never change the assessment, tier or action.

Inputs are assumed to have passed the Finding validator. Violations of that contract
(duplicate or unregistered subjects, mismatched pins) raise EngineError instead of
being guessed around.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime

from roboguard.contracts import (
    RECORD_COMPLIANT,
    REFER_MANUAL_ASSESSMENT,
    Assessment,
    CaseContext,
    DecisionProposal,
    Finding,
    Obligation,
    PrecedentMatch,
    Rule,
    RuleOutcome,
    RuleStatus,
    Status,
    UnresolvedQuestion,
)
from roboguard.policy import PolicyPack
from roboguard.precedents import disagreement_reasons


class EngineError(ValueError):
    """Inputs violate the engine's contract; indicates an upstream bug, not case data."""


def decide(
    pack: PolicyPack,
    context: CaseContext,
    obligations: Iterable[Obligation],
    findings: Iterable[Finding],
    *,
    halted_reason: str | None = None,
    unsupported_reason: str | None = None,
    precedents: Iterable[PrecedentMatch] = (),
    decision_id: str | None = None,
    now: datetime | None = None,
) -> DecisionProposal:
    """Compute the disposition for one case revision.

    obligations:   every (rule, subject) the workflow registered; each needs a finding.
    findings:      at most one current finding per (rule, subject).
    halted_reason: set when the workflow stopped early (budget, error); forces INCOMPLETE.
    unsupported_reason: set when the scope check found the case outside the policy's scope;
                   forces UNSUPPORTED with manual referral.
    precedents:    similar past decisions; a disagreeing reviewer decision requires review.
    """
    _check_pins(pack, context)
    expected = _group_obligations(pack, obligations)
    received = _group_findings(context, expected, findings)

    outcomes = {
        rid: _aggregate(rule, expected[rid], received[rid]) for rid, rule in pack.rules.items()
    }
    questions = tuple(
        _question(received[o.rule_id][s]) for o in outcomes.values() for s in o.unknown_subjects
    )

    confirmed = [pack.tier(o.tier_id) for o in outcomes.values() if o.failed_subjects]
    highest = max(confirmed, key=lambda t: t.rank, default=None)
    statuses = {o.status for o in outcomes.values()}

    reasons: list[str] = []
    if unsupported_reason:
        assessment, action = Assessment.UNSUPPORTED, REFER_MANUAL_ASSESSMENT
        reasons.append(f"outside the policy's scope: {unsupported_reason}")
    elif halted_reason or RuleStatus.PENDING in statuses:
        assessment, action = Assessment.INCOMPLETE, REFER_MANUAL_ASSESSMENT
        pending = [o.rule_id for o in outcomes.values() if o.status is RuleStatus.PENDING]
        detail = halted_reason or f"pending rules {', '.join(pending)}"
        reasons.append(f"investigation incomplete: {detail}")
    elif RuleStatus.UNKNOWN in statuses:
        assessment = Assessment.UNRESOLVED
        action = highest.action_id if highest else REFER_MANUAL_ASSESSMENT
        reasons.append("unresolved subjects require manual assessment")
    elif RuleStatus.FAIL in statuses:
        assert highest is not None  # a FAIL rule always has a failed subject
        assessment, action = Assessment.VIOLATIONS_FOUND, highest.action_id
    else:
        assessment, action = Assessment.COMPLIANT, RECORD_COMPLIANT

    if highest and highest.approval_required:
        reasons.append(f"tier {highest.tier_id} action {highest.action_id} requires approval")

    precedents = tuple(precedents)
    failed_rules = [o.rule_id for o in outcomes.values() if o.status is RuleStatus.FAIL]
    reasons += disagreement_reasons(precedents, highest.tier_id if highest else None, failed_rules)

    return DecisionProposal(
        decision_id=decision_id or uuid.uuid4().hex,
        created_at=now or datetime.now(UTC),
        context=context,
        assessment=assessment,
        rule_outcomes=outcomes,
        highest_tier=highest.tier_id if highest else None,
        primary_action=action,
        requires_human_review=bool(reasons),
        review_reasons=tuple(reasons),
        unresolved_questions=questions,
        precedents_used=precedents,
    )


# ======================================================================================== helpers


def _check_pins(pack: PolicyPack, context: CaseContext) -> None:
    if (context.policy_id, context.policy_version, context.policy_sha256) != (
        pack.policy_id,
        pack.version,
        pack.sha256,
    ):
        raise EngineError("case context is pinned to a different policy pack")


def _group_obligations(pack: PolicyPack, obligations: Iterable[Obligation]) -> dict[str, set[str]]:
    expected: dict[str, set[str]] = defaultdict(set)
    for o in obligations:
        if o.rule_id not in pack.rules:
            raise EngineError(f"obligation for unknown rule {o.rule_id!r}")
        expected[o.rule_id].add(o.subject_id)
    return expected


def _group_findings(
    context: CaseContext, expected: dict[str, set[str]], findings: Iterable[Finding]
) -> dict[str, dict[str, Finding]]:
    pins = (context.policy_id, context.policy_version, context.case_id, context.revision)
    received: dict[str, dict[str, Finding]] = defaultdict(dict)
    for f in findings:
        if (f.policy_id, f.policy_version, f.case_id, f.revision) != pins:
            raise EngineError(f"finding {f.finding_id} is pinned to a different case or policy")
        if f.subject_id not in expected.get(f.rule_id, ()):
            raise EngineError(
                f"finding {f.finding_id}: no obligation for {f.rule_id}/{f.subject_id}"
            )
        if f.subject_id in received[f.rule_id]:
            raise EngineError(f"multiple current findings for {f.rule_id}/{f.subject_id}")
        received[f.rule_id][f.subject_id] = f
    return received


def _question(f: Finding) -> UnresolvedQuestion:
    # Subjects the engine reclassified to UNKNOWN carry no specialist evidence request.
    return UnresolvedQuestion(
        rule_id=f.rule_id,
        subject_id=f.subject_id,
        finding_id=f.finding_id,
        requested_evidence=f.requested_evidence if f.status is Status.UNKNOWN else (),
    )


def _aggregate(rule: Rule, subjects: set[str], findings: dict[str, Finding]) -> RuleOutcome:
    """FAIL > UNKNOWN > PASS > NOT_APPLICABLE; any missing finding leaves the rule PENDING.

    Fail-closed reclassifications to UNKNOWN (recorded in notes):
      * a subject marked N/A when the rule forbids subject-level N/A
      * a rule whose subjects are all N/A when the rule forbids rule-level N/A
    """
    failed, unknown, passed, na, notes = [], [], [], [], []
    for sid in sorted(findings):
        status = findings[sid].status
        if status is Status.NOT_APPLICABLE and not rule.subject_na_permitted:
            notes.append(f"{sid}: NOT_APPLICABLE not permitted for this rule; treated as UNKNOWN")
            status = Status.UNKNOWN
        {Status.FAIL: failed, Status.UNKNOWN: unknown, Status.PASS: passed}.get(status, na).append(
            sid
        )

    if na and not (failed or unknown or passed) and not rule.rule_na_permitted:
        notes.append("rule-level NOT_APPLICABLE not permitted; treated as UNKNOWN")
        unknown, na = na, []

    pending = sorted(subjects - findings.keys())
    if pending or not subjects:
        status = RuleStatus.PENDING
    elif failed:
        status = RuleStatus.FAIL
    elif unknown:
        status = RuleStatus.UNKNOWN
    elif passed:
        status = RuleStatus.PASS
    else:
        status = RuleStatus.NOT_APPLICABLE

    return RuleOutcome(
        rule_id=rule.rule_id,
        tier_id=rule.tier_id,
        status=status,
        failed_subjects=tuple(failed),
        unknown_subjects=tuple(unknown),
        pending_subjects=tuple(pending),
        finding_ids=tuple(findings[s].finding_id for s in sorted(findings)),
        notes=tuple(notes),
    )
