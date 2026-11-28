"""Policy registry tests.

Parser behaviour is tested against a synthetic fixture pack so these tests do not
break when real policy content changes. Real packs are checked only for structural
invariants that every guide-conformant pack must satisfy.
"""

from pathlib import Path

import pytest

from roboguard import config
from roboguard.contracts import Status
from roboguard.policy import PolicyError, PolicyRegistry, parse_policy
from roboguard.policy.registry import INVALID_STATUS

FIXTURE = Path(__file__).parent / "fixtures" / "three_tier_policy.md"


@pytest.fixture(scope="module")
def fixture_text() -> str:
    return FIXTURE.read_text()


@pytest.fixture(scope="module")
def pack(fixture_text):
    return parse_policy(fixture_text)


def _mutate(text: str, old: str, new: str) -> str:
    assert old in text
    return text.replace(old, new, 1)


# ============================================================================ parser


def test_metadata(pack):
    assert (pack.policy_id, pack.version, pack.status) == ("fixture-pack", "0.1.0", "adopted")
    assert pack.profile == "fixture-profile"
    assert len(pack.sha256) == 64


def test_tiers_are_policy_defined_and_ordered_by_table_row(pack):
    assert [(t.tier_id, t.rank) for t in pack.tiers.values()] == [
        ("LOW", 1),
        ("MID", 2),
        ("HIGH", 3),
    ]
    assert pack.tier("HIGH").action_id == "STOP_AND_REVIEW"
    assert [t.tier_id for t in pack.tiers.values() if t.approval_required] == ["HIGH"]


def test_rules_parsed_with_all_outcome_criteria(pack):
    assert list(pack.rules) == ["A-1", "B-1", "C-1"]
    for rule in pack.rules.values():
        assert set(rule.outcome_criteria) == set(Status)
    assert [r.rule_id for r in pack.rules_for_capability("cap_alpha")] == ["A-1", "C-1"]
    assert pack.capabilities == {"cap_alpha", "cap_beta"}


def test_not_applicable_permissions(pack):
    def perms(rid):
        return (pack.rules[rid].rule_na_permitted, pack.rules[rid].subject_na_permitted)

    assert perms("A-1") == (False, False)  # bare "Not permitted."
    assert perms("B-1") == (False, True)  # "Not permitted for the rule as a whole; ..."
    assert perms("C-1") == (True, True)  # an evidence condition


def test_shared_sections_available(pack):
    assert "Shared definitions" in pack.section("Terminology")


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        ("rule_count: 3", "rule_count: 4", "rule_count"),
        ("- **Boundary:** None.\n\n### B-1", "\n### B-1", "missing fields"),
        ("- **Tier:** LOW", "- **Tier:** NOPE", "not in tier table"),
        ("| No | MID |", "| No | LOW |", "duplicate tier"),
        ("| Approval required |", "| Sign-off |", "missing columns"),
        ("| Yes | HIGH |", "| Maybe | HIGH |", "Yes/No"),
        ("- **Capability:** cap_beta", "- **Owner:** someone", "unrecognized field"),
        ("### C-1 — Conditional", "### A-1 — Conditional", "duplicate rule"),
        ("profile: fixture-profile\n", "", "frontmatter missing"),
    ],
)
def test_malformed_packs_fail_closed(fixture_text, old, new, error):
    with pytest.raises(PolicyError, match=error):
        parse_policy(_mutate(fixture_text, old, new))


def test_missing_frontmatter_fails_closed(fixture_text):
    with pytest.raises(PolicyError, match="frontmatter"):
        parse_policy(fixture_text.split("---\n", 2)[2])


# ============================================================================ registry


def _registry_with_fixture(tmp_path, status="adopted", version="0.1.0") -> PolicyRegistry:
    text = _mutate(FIXTURE.read_text(), "status: adopted", f"status: {status}")
    text = _mutate(text, "version: '0.1.0'", f"version: '{version}'")
    target = tmp_path / "fixture-pack" / version / "policy.md"
    target.parent.mkdir(parents=True)
    target.write_text(text)
    return PolicyRegistry(tmp_path)


def test_draft_requires_explicit_opt_in(tmp_path):
    reg = _registry_with_fixture(tmp_path, status="draft")
    with pytest.raises(PolicyError, match="draft"):
        reg.load("fixture-pack", "0.1.0")
    assert reg.load("fixture-pack", "0.1.0", allow_draft=True).status == "draft"


def test_unknown_status_rejected(tmp_path):
    reg = _registry_with_fixture(tmp_path, status="retired")
    with pytest.raises(PolicyError, match="non-loadable"):
        reg.load("fixture-pack", "0.1.0", allow_draft=True)


def test_directory_must_match_declared_version(tmp_path):
    reg = _registry_with_fixture(tmp_path)
    (tmp_path / "fixture-pack" / "0.1.0").rename(tmp_path / "fixture-pack" / "9.9.9")
    with pytest.raises(PolicyError, match="directory implies"):
        reg.load("fixture-pack", "9.9.9")


# ============================================================================ real packs


def _real_packs():
    reg = PolicyRegistry(config.POLICY_DIR)
    return [
        (reg, p) for p in reg.available() if p.status != INVALID_STATUS
    ]  # legacy packs predating the structured format are listed as invalid


@pytest.mark.parametrize(("reg", "listing"), _real_packs(), ids=lambda x: getattr(x, "version", ""))
def test_every_real_pack_satisfies_structural_invariants(reg, listing):
    pack = reg.load(listing.policy_id, listing.version, allow_draft=True)
    assert pack.rules, "pack has no rules"
    assert sorted(t.rank for t in pack.tiers.values()) == list(range(1, len(pack.tiers) + 1))
    assert all(r.tier_id in pack.tiers for r in pack.rules.values())
    assert any(t.approval_required for t in pack.tiers.values())


def test_at_least_one_real_pack_is_loadable():
    assert _real_packs()
