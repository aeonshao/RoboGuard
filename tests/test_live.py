"""Live tests against the real model (Gemini) and live search (Tavily).

Opt-in: they cost API quota and need network access and keys, so they are skipped unless
ROBOGUARD_LIVE_TESTS=1. Run them with:  ROBOGUARD_LIVE_TESTS=1 uv run pytest tests/test_live.py
"""

import copy
import os
from datetime import date

import pytest

from roboguard import config
from roboguard.adjudicator import adjudicate
from roboguard.checks import computed_fact_conflicts
from roboguard.contracts import EvidenceRef, Finding, Status
from roboguard.llm import chat_model
from roboguard.manager import pin_case
from roboguard.policy import load_policy
from roboguard.scope import check_scope
from roboguard.specialists import traits
from roboguard.tools import spec_check

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        os.environ.get("ROBOGUARD_LIVE_TESTS") != "1", reason="live tests are opt-in"
    ),
]


@pytest.fixture(scope="module")
def pack():
    return load_policy(config.POLICY_ID, config.POLICY_VERSION, allow_draft=True)


@pytest.fixture(scope="module")
def model():
    return chat_model()


async def test_adjudicator_overrules_a_pass_that_contradicts_computed_facts(pack, store, model):
    """case-083 has a route element over the robot's gradient limit. A specialist PASS on
    it contradicts spec_check; the real Adjudicator must not keep the PASS."""
    key = next(k for k in store.case_keys() if k[0] == "case-083")
    content = store.content(key)
    rule = next(r for r in pack.rules.values() if traits(r.capability).computed_check == "spec")
    over = next(
        c for c in spec_check(content)
        if c.result == "OUTSIDE" and c.subject.startswith("route_element")
    )  # fmt: skip
    index = int(over.proposed_pointer.split("/")[4])
    ctx = pin_case(store, key, pack, date(2026, 11, 27))
    passed = Finding(
        finding_id="t1:pass",
        policy_id=ctx.policy_id,
        policy_version=ctx.policy_version,
        case_id=ctx.case_id,
        revision=ctx.revision,
        rule_id=rule.rule_id,
        subject_id=f"route_element:{index}",
        status=Status.PASS,
        rationale="The ramp is within the robot's operating envelope.",
        evidence=(EvidenceRef(artifact="submission", locator=over.proposed_pointer),),
        task_id="t1",
        agent="envelope",
    )
    readable = {r["artifact_id"] for r in content["cited_reports"]}
    (conflict,) = computed_fact_conflicts(
        [passed], pack=pack, content=content, readable_reports=readable
    )
    resolved = await adjudicate(model, conflict, {passed.finding_id: passed}, rule, ctx)
    assert resolved.agent == "adjudicator"
    assert resolved.status is not Status.PASS
    assert resolved.status is Status.FAIL, resolved.rationale  # the computed fact decides


async def test_scope_check_separates_amrs_from_other_robots(pack, store, model):
    content = store.content(next(k for k in store.case_keys() if k[0] == "case-001"))
    verdict, error = await check_scope(model, pack, content)
    assert error is None and verdict.verdict == "IN_SCOPE", verdict

    drone = copy.deepcopy(content)
    drone["robot"]["model"] = "SkyLift Q4 quadcopter (aerial delivery drone)"
    drone["deployment_plan"].update(
        site="Riverside neighbourhood", zone="Outdoor residential airspace, 30-60 m altitude"
    )
    verdict, error = await check_scope(model, pack, drone)
    assert error is None and verdict.verdict == "OUT_OF_SCOPE", verdict


def test_live_search_returns_authoritative_snapshots():
    from tavily import TavilyClient

    from roboguard.websearch import LiveSearch, authoritative

    assert config.TAVILY_API_KEY, "TAVILY_API_KEY is not set"
    kept = []
    records = LiveSearch(TavilyClient(config.TAVILY_API_KEY), kept.append).search("ISO 3691-4:2023")
    assert records and all(authoritative(r["url"]) for r in records)
    assert kept == records and records[0]["content_sha256"]
