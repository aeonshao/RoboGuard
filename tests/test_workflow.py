"""Orchestration tests: the full LangGraph review with a role-aware fake model.

Everything except the LLM is real: MCP server and tokens, specialist runner, Finding
validator, conflict detection, Policy Engine. The fake model reads each prompt's role
header and answers like that role, so routing, coverage backstops, N/A closure, budgets
and adjudication can be tested deterministically. Rule IDs and tiers come from the pack.
"""

from datetime import date

import pytest
from conftest import MCP_SECRET
from fakes import FakeReviewModel

from roboguard.capabilities import CapabilityRegistry
from roboguard.contracts import Assessment, EvidenceRef, Finding, Status
from roboguard.mcp.credentials import TokenIssuer
from roboguard.policy import PolicyRegistry
from roboguard.specialists.runner import Budget
from roboguard.workflow.adjudicator import adjudicate
from roboguard.workflow.manager import ReviewDeps, pin_case, review_case
from roboguard.workflow.state import Conflict
from roboguard.workflow.validator import reference_resolves, validate_findings

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def pack():
    return PolicyRegistry().load("indoor-amr-deployment-readiness", "1.1.0", allow_draft=True)


@pytest.fixture(scope="module")
def registry():
    return CapabilityRegistry()


async def review(pack, registry, store, base_url, case_id="case-001", **model_kw):
    model = FakeReviewModel(**model_kw)
    deps = ReviewDeps(
        pack=pack,
        registry=registry,
        store=store,
        model=model,
        issuer=TokenIssuer(MCP_SECRET),
        mcp_url=base_url,
        max_rounds=3,
        max_attempts=2,
        concurrency=4,
        budget=Budget(model_calls=6, tool_calls=6),
    )
    key = next(k for k in store.case_keys() if k[0] == case_id)
    state = await review_case(deps, pin_case(store, key, pack, date(2026, 11, 27)))
    return state, model


def rule_where(pack, registry, predicate):
    return next(r for r in pack.rules.values() if predicate(r, registry.traits(r.capability)))


# ============================================================================ full runs


async def test_clean_case_is_compliant_and_every_rule_is_covered(pack, registry, store, base_url):
    state, model = await review(pack, registry, store, base_url)
    d = state["decision"]
    assert (d.assessment, d.primary_action, state["halted_reason"]) == (
        Assessment.COMPLIANT,
        "RECORD_COMPLIANT",
        None,
    )
    assert set(d.rule_outcomes) == set(pack.rules)
    # empty plan: the manager's backstop dispatched every non-intake capability
    dispatched = {r.task.capability for r in state["tasks"]}
    assert dispatched == pack.capabilities
    assert any(e.action == "adjusted plan" for e in state["trajectory"])
    assert model.calls[0] == "Intake Specialist" and "Case Supervisor" in model.calls


async def test_failure_sets_tier_from_the_pack(pack, registry, store, base_url):
    rule = rule_where(pack, registry, lambda r, t: t.always_screen)
    state, _ = await review(pack, registry, store, base_url, statuses={rule.rule_id: "FAIL"})
    d = state["decision"]
    assert (d.assessment, d.highest_tier) == (Assessment.VIOLATIONS_FOUND, rule.tier_id)
    assert d.primary_action == pack.tier(rule.tier_id).action_id


async def test_manifest_na_closes_only_non_screening_rules(pack, registry, store, base_url):
    closable = rule_where(
        pack, registry, lambda r, t: not t.always_screen and r.rule_na_permitted
        and len(pack.rules_for_capability(r.capability)) == 1,
    )  # fmt: skip
    screening = rule_where(pack, registry, lambda r, t: t.always_screen and r.rule_na_permitted)
    manifest = {closable.rule_id: ("NOT_APPLICABLE", []), screening.rule_id: ("NOT_APPLICABLE", [])}
    state, _ = await review(pack, registry, store, base_url, manifest=manifest)
    dispatched = {r.task.capability for r in state["tasks"][1:]}
    assert closable.capability not in dispatched  # routing changed by the case
    assert screening.capability in dispatched  # screening cannot be skipped
    outcomes = state["decision"].rule_outcomes
    assert outcomes[closable.rule_id].status == "NOT_APPLICABLE"
    assert outcomes[screening.rule_id].status == "PASS"


async def test_supervisor_routing_is_validated(pack, registry, store, base_url):
    plan = [
        {"capability": "made_up", "rule_ids": ["X"], "question": "q"},
        {"capability": sorted(pack.capabilities)[0], "rule_ids": list(pack.rules), "question": "q"},
    ]
    state, _ = await review(pack, registry, store, base_url, plan_tasks=plan)
    details = [e.detail for e in state["trajectory"] if e.action == "adjusted plan"]
    assert any("unknown capability 'made_up'" in d for d in details)
    assert any("not served by" in d for d in details)
    assert state["decision"].assessment is Assessment.COMPLIANT


async def test_silent_specialist_exhausts_budget_and_case_is_incomplete(
    pack, registry, store, base_url
):
    spec = registry.specialist_for(
        rule_where(pack, registry, lambda r, t: t.always_screen).capability
    )
    state, _ = await review(pack, registry, store, base_url, silent={spec.title})
    d = state["decision"]
    assert d.assessment is Assessment.INCOMPLETE
    assert "budget exhausted" in state["halted_reason"]
    errors = [r for r in state["tasks"] if r.specialist == spec.name]
    assert len(errors) >= 2 and all(r.error for r in errors)


async def test_prerequisites_run_first(pack, registry, store, base_url):
    state, _ = await review(pack, registry, store, base_url)
    order = [r.task.capability for r in state["tasks"] if r.round == 1]
    for cap in order:
        for prereq in registry.traits(cap).prerequisites & set(order):
            assert order.index(prereq) < order.index(cap)


async def test_computed_fact_conflict_is_adjudicated(pack, registry, store, base_url):
    """case-083 has a route element over the gradient limit. A specialist PASS on it
    contradicts spec_check; the adjudicator's FAIL replaces it."""
    rule = rule_where(pack, registry, lambda r, t: t.computed_check == "spec")
    content = store.content(next(k for k in store.case_keys() if k[0] == "case-083"))
    subjects = [
        f"route_element:{i}" for i in range(len(content["deployment_plan"]["route_elements"]))
    ]
    state, model = await review(
        pack, registry, store, base_url, case_id="case-083",
        manifest={rule.rule_id: ("APPLICABLE", subjects)},
        resolution={"status": "FAIL", "rationale": "computed gradient exceeds the limit"},
    )  # fmt: skip
    assert "Semantic Adjudicator" in model.calls
    outcome = state["decision"].rule_outcomes[rule.rule_id]
    assert outcome.status == "FAIL"
    assert any(e.actor == "adjudicator" for e in state["trajectory"])


async def test_unknown_triggers_follow_up_then_manual_review(pack, registry, store, base_url):
    rule = rule_where(pack, registry, lambda r, t: t.always_screen)
    plan = [{"capability": rule.capability, "rule_ids": [rule.rule_id],
             "subject_ids": ["submission"], "question": "Find the missing record."}]  # fmt: skip
    state, _ = await review(
        pack, registry, store, base_url, statuses={rule.rule_id: "UNKNOWN"}, plan_tasks=plan
    )
    attempts = state["attempts"][f"{rule.rule_id}|submission"]
    assert attempts == 2  # initial + one follow-up, then the attempt limit
    d = state["decision"]
    assert d.assessment is Assessment.UNRESOLVED and d.requires_human_review


# ============================================================================ validator


def _finding(ctx, **kw) -> Finding:
    base = dict(
        finding_id="f",
        policy_id=ctx.policy_id,
        policy_version=ctx.policy_version,
        case_id=ctx.case_id,
        revision=ctx.revision,
        rule_id="R",
        subject_id="submission",
        status=Status.PASS,
        rationale="r",
        task_id="t",
        agent="a",
        evidence=(EvidenceRef(artifact="submission", locator="/content/robot"),),
    )
    return Finding(**{**base, **kw})


def test_references_must_resolve(store):
    key = next(k for k in store.case_keys() if k[0] == "case-098")
    assert reference_resolves(
        store, key, EvidenceRef(artifact="submission", locator="/content/robot/model")
    )
    assert not reference_resolves(
        store, key, EvidenceRef(artifact="submission", locator="/content/nope")
    )
    assert reference_resolves(
        store, key, EvidenceRef(artifact="ECO-114", locator="/content/result")
    )
    assert not reference_resolves(store, key, EvidenceRef(artifact="ECO-999", locator="/content"))


def test_validator_rejections(pack, store):
    key = next(k for k in store.case_keys() if k[0] == "case-001")
    ctx = pin_case(store, key, pack, date(2026, 11, 27))
    from roboguard.contracts import InvestigationTask

    task = InvestigationTask(task_id="t", capability="c", rule_ids=("R",), question="q")
    kw = dict(task=task, agent="a", context=ctx, store=store, catalog_ids={"submission"},
              expected_pairs=None, inspected={"complete scope"})  # fmt: skip
    cases = {
        "pinned": _finding(ctx, case_id="other"),
        "identity": _finding(ctx, agent="b"),
        "assigned": _finding(ctx, rule_id="Q"),
        "catalog": _finding(ctx, subject_id="claim:99"),
        "resolve": _finding(ctx, evidence=(EvidenceRef(artifact="submission", locator="/x"),)),
        "inspected_scope": _finding(
            ctx, status=Status.FAIL, evidence=(), inspected_scope=("made up",)
        ),
    }
    for expected, f in cases.items():
        accepted, rejected = validate_findings([f], **kw)
        assert not accepted and expected in rejected[0].reason, expected
    ok = _finding(ctx, status=Status.FAIL, evidence=(), inspected_scope=("complete scope",))
    assert validate_findings([ok], **kw)[0] == [ok]


# ============================================================================ adjudicator


async def test_adjudicator_output_is_revalidated(pack, store):
    key = next(k for k in store.case_keys() if k[0] == "case-001")
    ctx = pin_case(store, key, pack, date(2026, 11, 27))
    rule = next(iter(pack.rules.values()))
    target = _finding(ctx, finding_id="target", rule_id=rule.rule_id)
    conflict = Conflict(conflict_id="c1", kind="COMPUTED_FACT", rule_id=rule.rule_id,
                        subject_id="submission", finding_id="target", facts=("x",))  # fmt: skip
    findings = {"target": target}
    # PASS citing an unknown finding ID has no support -> UNKNOWN for manual review
    model = FakeReviewModel(resolution={"status": "FAIL", "rationale": "r"})
    model.resolution["supporting_finding_ids"] = ["invented"]
    resolved = await adjudicate(model, conflict, findings, rule, ctx)
    assert resolved.status is Status.UNKNOWN and resolved.agent == "adjudicator"
    # supported FAIL inherits the supporting finding's evidence
    model = FakeReviewModel(resolution={"status": "FAIL", "rationale": "r"})
    resolved = await adjudicate(model, conflict, findings, rule, ctx)
    assert resolved.status is Status.FAIL and resolved.evidence == target.evidence
