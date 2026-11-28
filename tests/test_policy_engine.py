"""Policy Engine tests.

Behaviour is tested on the synthetic three-tier pack (LOW < MID < HIGH; only HIGH needs
approval; A-1 forbids N/A, B-1 allows subject-level N/A only, C-1 allows N/A).
The final test replays the dataset's labelled dispositions through the real pack.
"""

from datetime import UTC, datetime

import pytest
from conftest import make_context

from roboguard.contracts import (
    RECORD_COMPLIANT,
    REFER_MANUAL_ASSESSMENT,
    Assessment,
    EvidenceRef,
    Finding,
    Obligation,
    RuleStatus,
    Status,
)
from roboguard.policy_engine import EngineError, decide

REF = (EvidenceRef(artifact="submission", locator="/"),)
S = Status


@pytest.fixture
def ctx(fixture_pack):
    return make_context(fixture_pack)


def finding(ctx, rule_id, subject_id, status, **kw) -> Finding:
    return Finding(
        finding_id=f"{rule_id}:{subject_id}",
        policy_id=ctx.policy_id,
        policy_version=ctx.policy_version,
        case_id=ctx.case_id,
        revision=ctx.revision,
        rule_id=rule_id,
        subject_id=subject_id,
        status=status,
        rationale="r",
        evidence=kw.pop("evidence", REF),
        **kw,
    )


def run(pack, ctx, results: dict[tuple[str, str], Status | None], **kw):
    """results maps (rule, subject) -> status; None registers the obligation with no finding."""
    obligations = [Obligation(rule_id=r, subject_id=s) for r, s in results]
    findings = [finding(ctx, r, s, st) for (r, s), st in results.items() if st is not None]
    return decide(pack, ctx, obligations, findings, **kw)


ALL_PASS = {("A-1", "sub"): S.PASS, ("B-1", "w1"): S.PASS, ("C-1", "g1"): S.PASS}


# ============================================================================ assessment


def test_compliant(fixture_pack, ctx):
    d = run(fixture_pack, ctx, ALL_PASS)
    assert (d.assessment, d.primary_action, d.highest_tier) == (
        Assessment.COMPLIANT,
        RECORD_COMPLIANT,
        None,
    )
    assert not d.requires_human_review and not d.review_reasons


def test_violation_without_approval_tier(fixture_pack, ctx):
    d = run(fixture_pack, ctx, {**ALL_PASS, ("A-1", "sub"): S.FAIL})
    assert (d.assessment, d.highest_tier, d.primary_action) == (
        Assessment.VIOLATIONS_FOUND,
        "LOW",
        "NOTE_IT",
    )
    assert not d.requires_human_review


def test_violation_with_approval_tier(fixture_pack, ctx):
    d = run(fixture_pack, ctx, {**ALL_PASS, ("C-1", "g1"): S.FAIL})
    assert (d.highest_tier, d.primary_action, d.requires_human_review) == (
        "HIGH",
        "STOP_AND_REVIEW",
        True,
    )


def test_highest_tier_uses_rank_not_name(fixture_pack, ctx):
    # "LOW" > "HIGH" alphabetically; rank must decide.
    d = run(fixture_pack, ctx, {**ALL_PASS, ("A-1", "sub"): S.FAIL, ("C-1", "g1"): S.FAIL})
    assert d.highest_tier == "HIGH"


def test_unresolved_without_violation(fixture_pack, ctx):
    d = run(fixture_pack, ctx, {**ALL_PASS, ("B-1", "w1"): S.UNKNOWN})
    assert (d.assessment, d.primary_action, d.highest_tier) == (
        Assessment.UNRESOLVED,
        REFER_MANUAL_ASSESSMENT,
        None,
    )
    assert d.requires_human_review
    assert [(q.rule_id, q.subject_id) for q in d.unresolved_questions] == [("B-1", "w1")]


def test_unresolved_keeps_confirmed_tier_action(fixture_pack, ctx):
    d = run(fixture_pack, ctx, {**ALL_PASS, ("A-1", "sub"): S.FAIL, ("B-1", "w1"): S.UNKNOWN})
    assert (d.assessment, d.highest_tier, d.primary_action) == (
        Assessment.UNRESOLVED,
        "LOW",
        "NOTE_IT",
    )
    assert d.requires_human_review


def test_unknown_does_not_raise_confirmed_tier(fixture_pack, ctx):
    d = run(fixture_pack, ctx, {**ALL_PASS, ("A-1", "sub"): S.FAIL, ("C-1", "g1"): S.UNKNOWN})
    assert d.highest_tier == "LOW"


def test_missing_finding_is_incomplete_and_preserves_confirmed_failures(fixture_pack, ctx):
    d = run(fixture_pack, ctx, {**ALL_PASS, ("C-1", "g1"): S.FAIL, ("C-1", "g2"): None})
    c1 = d.rule_outcomes["C-1"]
    assert (c1.status, c1.failed_subjects, c1.pending_subjects) == (
        RuleStatus.PENDING,
        ("g1",),
        ("g2",),
    )
    assert (d.assessment, d.primary_action, d.highest_tier) == (
        Assessment.INCOMPLETE,
        REFER_MANUAL_ASSESSMENT,
        "HIGH",
    )
    assert d.requires_human_review


def test_rule_with_no_obligations_is_pending(fixture_pack, ctx):
    results = {k: v for k, v in ALL_PASS.items() if k[0] != "B-1"}
    d = run(fixture_pack, ctx, results)
    assert d.rule_outcomes["B-1"].status is RuleStatus.PENDING
    assert d.assessment is Assessment.INCOMPLETE


def test_halted_workflow_is_incomplete(fixture_pack, ctx):
    d = run(fixture_pack, ctx, ALL_PASS, halted_reason="token budget exhausted")
    assert d.assessment is Assessment.INCOMPLETE
    assert any("token budget" in r for r in d.review_reasons)


# ============================================================================ rule aggregation


def test_fail_precedes_unknown_and_both_subject_lists_kept(fixture_pack, ctx):
    d = run(
        fixture_pack,
        ctx,
        {**ALL_PASS, ("B-1", "w1"): S.UNKNOWN, ("B-1", "w2"): S.FAIL, ("B-1", "w3"): S.PASS},
    )
    b1 = d.rule_outcomes["B-1"]
    assert (b1.status, b1.failed_subjects, b1.unknown_subjects) == (
        RuleStatus.FAIL,
        ("w2",),
        ("w1",),
    )


def test_pass_with_na_subjects_is_pass(fixture_pack, ctx):
    d = run(fixture_pack, ctx, {**ALL_PASS, ("B-1", "w2"): S.NOT_APPLICABLE})
    assert d.rule_outcomes["B-1"].status is RuleStatus.PASS


def test_all_na_where_rule_level_na_permitted(fixture_pack, ctx):
    d = run(fixture_pack, ctx, {**ALL_PASS, ("C-1", "g1"): S.NOT_APPLICABLE})
    assert d.rule_outcomes["C-1"].status is RuleStatus.NOT_APPLICABLE
    assert d.assessment is Assessment.COMPLIANT


def test_all_na_where_only_subject_na_permitted_fails_closed(fixture_pack, ctx):
    d = run(fixture_pack, ctx, {**ALL_PASS, ("B-1", "w1"): S.NOT_APPLICABLE})
    b1 = d.rule_outcomes["B-1"]
    assert (b1.status, b1.unknown_subjects) == (RuleStatus.UNKNOWN, ("w1",))
    assert b1.notes and d.assessment is Assessment.UNRESOLVED


def test_subject_na_where_forbidden_fails_closed(fixture_pack, ctx):
    d = run(fixture_pack, ctx, {**ALL_PASS, ("A-1", "sub"): S.NOT_APPLICABLE})
    assert d.rule_outcomes["A-1"].status is RuleStatus.UNKNOWN
    (q,) = d.unresolved_questions
    assert (q.subject_id, q.requested_evidence) == ("sub", ())


def test_requested_evidence_reaches_question(fixture_pack, ctx):
    obligations = [Obligation(rule_id=r, subject_id=s) for r, s in ALL_PASS]
    findings = [finding(ctx, r, s, st) for (r, s), st in ALL_PASS.items() if r != "C-1"]
    findings.append(finding(ctx, "C-1", "g1", S.UNKNOWN, requested_evidence=("retest record",)))
    d = decide(fixture_pack, ctx, obligations, findings)
    assert d.unresolved_questions[0].requested_evidence == ("retest record",)


# ============================================================================ contract errors


def test_context_pinned_to_other_policy_rejected(fixture_pack, ctx):
    with pytest.raises(EngineError, match="different policy"):
        decide(fixture_pack, ctx.model_copy(update={"policy_sha256": "x"}), [], [])


def test_obligation_for_unknown_rule_rejected(fixture_pack, ctx):
    with pytest.raises(EngineError, match="unknown rule"):
        decide(fixture_pack, ctx, [Obligation(rule_id="Z-9", subject_id="s")], [])


def test_finding_without_obligation_rejected(fixture_pack, ctx):
    with pytest.raises(EngineError, match="no obligation"):
        decide(fixture_pack, ctx, [], [finding(ctx, "A-1", "sub", S.PASS)])


def test_duplicate_findings_rejected(fixture_pack, ctx):
    ob = [Obligation(rule_id="A-1", subject_id="sub")]
    f = finding(ctx, "A-1", "sub", S.PASS)
    with pytest.raises(EngineError, match="multiple"):
        decide(fixture_pack, ctx, ob, [f, f])


def test_finding_for_other_case_rejected(fixture_pack, ctx):
    ob = [Obligation(rule_id="A-1", subject_id="sub")]
    other = finding(ctx.model_copy(update={"case_id": "other"}), "A-1", "sub", S.PASS)
    with pytest.raises(EngineError, match="different case"):
        decide(fixture_pack, ctx, ob, [other])


# ============================================================================ recomputation


def test_recomputation_yields_same_digest(fixture_pack, ctx):
    a = run(fixture_pack, ctx, ALL_PASS, decision_id="a", now=datetime(2026, 1, 1, tzinfo=UTC))
    b = run(fixture_pack, ctx, ALL_PASS)
    assert a.digest() == b.digest()
    c = run(fixture_pack, ctx, {**ALL_PASS, ("A-1", "sub"): S.FAIL})
    assert a.digest() != c.digest()


# ============================================================================ dataset replay


def test_engine_reproduces_dataset_dispositions():
    """Feed each labelled case's rule statuses (one subject per rule) through the real pack
    and check the engine derives the labelled assessment, tier, action and review flag."""
    from roboguard.evaluation.dataset import load_evaluation_config, load_labels
    from roboguard.policy import PolicyRegistry

    cfg = load_evaluation_config()
    pack = PolicyRegistry().load(cfg.policy_id, cfg.policy_version, allow_draft=True)
    for label in load_labels().values():
        ctx = make_context(pack, label.case_id, label.revision)
        d = run(pack, ctx, {(rid, "all"): st for rid, st in label.rule_statuses.items()})
        got = (d.assessment.value, d.highest_tier, d.primary_action, d.requires_human_review)
        want = (
            label.assessment_status,
            label.highest_confirmed_tier,
            label.primary_action,
            label.requires_human_review,
        )
        assert got == want, label.case_id
