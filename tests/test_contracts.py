from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from roboguard.contracts import (
    Assessment,
    DecisionProposal,
    EvidenceRef,
    Finding,
    Status,
)

BASE = dict(
    finding_id="f1",
    policy_id="p",
    policy_version="1.1.0",
    case_id="case-001",
    revision=1,
    rule_id="R1.1",
    subject_id="configuration",
    rationale="r",
)
REF = EvidenceRef(artifact="submission", locator="robot.model")


def test_pending_is_not_a_finding_status():
    with pytest.raises(ValidationError):
        Finding(**BASE, status="PENDING")


@pytest.mark.parametrize("status", [Status.PASS, Status.FAIL])
def test_pass_fail_need_evidence_or_scope(status):
    with pytest.raises(ValidationError, match="requires evidence"):
        Finding(**BASE, status=status)
    Finding(**BASE, status=status, evidence=(REF,))
    Finding(**BASE, status=status, inspected_scope=("incident_record",))


def test_not_applicable_needs_evidence_not_just_scope():
    with pytest.raises(ValidationError, match="NOT_APPLICABLE"):
        Finding(**BASE, status=Status.NOT_APPLICABLE, inspected_scope=("claims",))
    Finding(**BASE, status=Status.NOT_APPLICABLE, evidence=(REF,))


def test_unknown_allowed_without_evidence():
    Finding(**BASE, status=Status.UNKNOWN, requested_evidence=("report VR-214",))


def test_findings_are_immutable():
    f = Finding(**BASE, status=Status.UNKNOWN)
    with pytest.raises(ValidationError):
        f.status = Status.PASS


def test_decision_digest_binds_content_not_identity():
    kw = dict(
        case_id="case-001",
        revision=1,
        policy_id="p",
        policy_version="1.1.0",
        assessment=Assessment.COMPLIANT,
        rule_outcomes={"R1.1": Status.PASS},
        finding_ids=("f1",),
        highest_tier=None,
        primary_action="RECORD_COMPLIANT",
        approval_required=False,
    )
    a = DecisionProposal(decision_id="d1", created_at=datetime.now(UTC), **kw)
    b = DecisionProposal(decision_id="d2", created_at=datetime(2020, 1, 1, tzinfo=UTC), **kw)
    assert a.digest() == b.digest()
    c = DecisionProposal(
        decision_id="d1", created_at=a.created_at, **{**kw, "approval_required": True}
    )
    assert a.digest() != c.digest()
