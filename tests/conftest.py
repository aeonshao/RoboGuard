"""Shared fixtures. The synthetic pack keeps component tests independent of real policy content."""

from datetime import date
from pathlib import Path

import pytest

from roboguard.contracts import CaseContext
from roboguard.policy import PolicyPack, parse_policy

FIXTURE_POLICY = Path(__file__).parent / "fixtures" / "three_tier_policy.md"


@pytest.fixture(scope="session")
def fixture_pack() -> PolicyPack:
    return parse_policy(FIXTURE_POLICY.read_text())


def make_context(pack: PolicyPack, case_id: str = "case-x", revision: int = 1) -> CaseContext:
    return CaseContext(
        case_id=case_id,
        revision=revision,
        policy_id=pack.policy_id,
        policy_version=pack.version,
        policy_profile=pack.profile,
        policy_sha256=pack.sha256,
        reference_date=date(2026, 11, 27),
        evidence_snapshot_id="snap",
    )
