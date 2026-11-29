"""Persistence, Action Service and review service tests (SQLite, fake model, real MCP)."""

import copy
from datetime import date

import pytest
from conftest import MCP_SECRET
from fakes import FakeReviewModel

from roboguard.actions import ActionService, DecisionMismatch
from roboguard.capabilities import CapabilityRegistry
from roboguard.evidence.store import EvidenceStore
from roboguard.mcp.credentials import TokenIssuer
from roboguard.policy import PolicyRegistry
from roboguard.service import ReviewService, UnsupportedSubmission, check_submission
from roboguard.specialists.runner import Budget
from roboguard.storage.db import init_db, make_engine, normalize_url
from roboguard.storage.repository import COMPLETED, FAILED, ReviewRepository
from roboguard.workflow.manager import ReviewDeps, pin_case, review_case

pytestmark = pytest.mark.anyio
REF = date(2026, 11, 27)


@pytest.fixture(scope="module")
def pack():
    return PolicyRegistry().load("indoor-amr-deployment-readiness", "1.1.0", allow_draft=True)


@pytest.fixture
def repo(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    init_db(engine)
    return ReviewRepository(engine)


def make_deps(pack, store, base_url, **model_kw):
    return ReviewDeps(
        pack=pack,
        registry=CapabilityRegistry(),
        store=store,
        model=FakeReviewModel(**model_kw),
        issuer=TokenIssuer(MCP_SECRET),
        mcp_url=base_url,
        max_rounds=2,
        max_attempts=2,
        concurrency=4,
        budget=Budget(model_calls=6, tool_calls=6),
    )


def key_of(store, case_id):
    return next(k for k in store.case_keys() if k[0] == case_id)


# ============================================================================ review service


async def test_review_is_persisted_and_retrievable(pack, store, base_url, repo):
    rule = next(iter(pack.rules.values()))
    service = ReviewService(
        make_deps(pack, store, base_url, statuses={rule.rule_id: "FAIL"}), repo, "fake"
    )
    streamed = []
    review_id = await service.review(key_of(store, "case-001"), REF, on_event=streamed.append)

    (summary,) = service.history()
    assert (summary.id, summary.status, summary.case_id) == (review_id, COMPLETED, "case-001")
    assert summary.highest_tier == rule.tier_id

    detail = service.detail(review_id)
    assert detail.decision["context"]["policy_sha256"] == pack.sha256
    assert detail.decision_digest and detail.reference_date == "2026-11-27"
    assert {f["rule_id"] for f in detail.findings} == set(pack.rules)  # current findings
    assert all(
        f["evidence"] or f["inspected_scope"] for f in detail.findings if f["status"] != "UNKNOWN"
    )
    assert detail.trajectory[0]["actor"] == "intake"
    assert detail.trajectory[-1]["actor"] == "policy engine"
    assert detail.usage["model_calls"] > 0
    assert [e.action for e in streamed] == [
        t["action"] for t in detail.trajectory
    ]  # live == stored

    kinds = [e["kind"] for e in repo.events(review_id)]
    assert kinds[:2] == ["DECISION_RECORDED", "ACTION_PROPOSED"]
    proposed = repo.events(review_id)[1]["payload"]
    assert proposed["executed"] is False  # alpha: actions are proposed, never executed


async def test_review_task_opened_only_when_review_required(pack, store, base_url, repo):
    service = ReviewService(make_deps(pack, store, base_url), repo, "fake")
    clean = service.detail(await service.review(key_of(store, "case-001"), REF))
    assert clean.summary.requires_human_review is False and clean.review_task is None

    rule = next(r for r in pack.rules.values() if pack.tier(r.tier_id).approval_required)
    service = ReviewService(
        make_deps(pack, store, base_url, statuses={rule.rule_id: "FAIL"}), repo, "fake"
    )
    flagged = service.detail(await service.review(key_of(store, "case-001"), REF))
    assert flagged.review_task["status"] == "OPEN" and flagged.review_task["reasons"]


async def test_infrastructure_failure_is_recorded_not_raised(
    pack, store, base_url, repo, monkeypatch
):
    async def boom(*args, **kwargs):
        raise ConnectionError("database unreachable")

    monkeypatch.setattr("roboguard.service.review_case", boom)
    service = ReviewService(make_deps(pack, store, base_url), repo, "fake")
    detail = service.detail(await service.review(key_of(store, "case-001"), REF))
    assert detail.summary.status == FAILED and "database unreachable" in detail.error


# ============================================================================ Action Service


async def test_action_service_refuses_a_tampered_decision(pack, store, base_url, repo):
    deps = make_deps(pack, store, base_url)
    context = pin_case(store, key_of(store, "case-001"), pack, REF)
    state = await review_case(deps, context)
    repo.start_review("r1", context, "fake")
    tampered = {
        **state,
        "decision": state["decision"].model_copy(update={"primary_action": "NOTHING"}),
    }
    with pytest.raises(DecisionMismatch):
        ActionService(repo, pack).record("r1", tampered)
    assert repo.get_review("r1").decision is None
    assert [e["kind"] for e in repo.events("r1")] == ["DECISION_REJECTED"]
    ActionService(repo, pack).record("r1", state)  # the genuine decision records fine
    assert repo.get_review("r1").summary.status == COMPLETED


# ============================================================================ submissions


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ([1, 2], "JSON object"),
        ({"hello": "world"}, "no deployment submission sections"),
        ({"robot": {}, "deployment_plan": "warehouse"}, "deployment_plan object"),
    ],
)
def test_unsupported_submissions_are_rejected(payload, reason):
    assert any(reason in p for p in check_submission(payload))


async def test_uploaded_submission_is_reviewed_and_survives_restart(pack, store, base_url, repo):
    content = copy.deepcopy(store.content(key_of(store, "case-001")))
    content["submitter_notes"] = "uploaded copy"
    service = ReviewService(make_deps(pack, store, base_url), repo, "fake")
    with pytest.raises(UnsupportedSubmission):
        service.submit({"note": "not a submission"})

    key = service.submit(content)
    assert key[0].startswith("upload-")
    assert service.submit({"id": "x", "revision": 9, "content": content}) == key  # idempotent
    review_id = await service.review(key, REF)
    assert service.detail(review_id).summary.status == COMPLETED

    restarted = ReviewService(make_deps(pack, EvidenceStore(), base_url), repo, "fake")
    assert key in restarted.cases()
    assert restarted.case_content(key)["submitter_notes"] == "uploaded copy"


# ============================================================================ database setup


def test_postgres_urls_use_psycopg3():
    for url in ("postgres://u:p@h:5432/db", "postgresql://u:p@h:5432/db"):
        assert normalize_url(url) == "postgresql+psycopg://u:p@h:5432/db"
    assert normalize_url("sqlite:///x.db") == "sqlite:///x.db"


class _BadKeyModel(FakeReviewModel):
    def _generate(self, *args, **kwargs):
        raise ValueError("400 INVALID_ARGUMENT: API key not valid. Please pass a valid API key.")


async def test_invalid_credentials_fail_the_review_at_once(pack, store, base_url, repo):
    deps = make_deps(pack, store, base_url)
    deps = deps.__class__(**{**deps.__dict__, "model": _BadKeyModel()})
    service = ReviewService(deps, repo, "fake")
    detail = service.detail(await service.review(key_of(store, "case-001"), REF))
    assert detail.summary.status == FAILED
    assert "rejected the configuration" in detail.error
    assert detail.decision is None  # nothing was recorded as a decision
