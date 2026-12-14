"""Persistence, Action Service, review service and reviewer UI tests
(SQLite, fake model, real MCP server; the UI runs headless with Streamlit's AppTest).
"""

import copy
import dataclasses
from datetime import date
from pathlib import Path

import pytest
import streamlit as st
from conftest import MCP_SECRET
from fakes import FakeReviewModel, WordCountEmbeddings
from sqlalchemy import select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from roboguard import service as service_module
from roboguard.database import (
    COMPLETED,
    FAILED,
    PrecedentRow,
    ReviewRepository,
    init_db,
    make_engine,
    normalize_url,
)
from roboguard.evidence import EvidenceStore
from roboguard.manager import ReviewDeps, pin_case, review_case
from roboguard.mcp_auth import TokenIssuer
from roboguard.policy import PolicyError, load_policy
from roboguard.runner import Budget
from roboguard.service import (
    ActionService,
    DecisionMismatch,
    ReviewActionError,
    ReviewService,
    UnsupportedSubmission,
    check_submission,
)
from roboguard.specialists import specialist_for

# ======================================================================================== storage

pytestmark = pytest.mark.anyio
REF = date(2026, 11, 27)


@pytest.fixture(scope="module")
def pack():
    return load_policy("indoor-amr-deployment-readiness", "1.1.0", allow_draft=True)


@pytest.fixture
def repo(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    init_db(engine)
    return ReviewRepository(engine)


def make_deps(pack, store, base_url, **model_kw):
    return ReviewDeps(
        pack=pack,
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
    assert [t["actor"] for t in detail.trajectory[:2]] == ["scope check", "intake"]
    assert detail.planning and detail.planning[0]["required"] > 0  # plan coverage stored
    assert detail.trajectory[-1]["actor"] == "policy engine"
    assert detail.usage["model_calls"] > 0
    assert [e.action for e in streamed] == [
        t["action"] for t in detail.trajectory
    ]  # live == stored

    # the rule's tier needs no approval, so its status change applies at once
    assert [e["kind"] for e in repo.events(review_id)] == [
        "DECISION_RECORDED",
        "ACTION_PROPOSED",
        "ACTION_APPLIED",
    ]
    assert detail.summary.workflow == "APPLIED"
    assert detail.applied_action["applied_by"] == "action_service"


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


def test_latest_reviews_returns_only_the_newest_review_of_each_case(pack, store, repo):
    one = pin_case(store, key_of(store, "case-001"), pack, REF)
    two = pin_case(store, key_of(store, "case-002"), pack, REF)
    repo.start_review("old", one, "fake")
    repo.fail_review("old", "boom")
    repo.start_review("other", two, "fake")
    repo.start_review("new", one, "fake")  # started last: the newest review of case-001
    latest = {(r.case_id, r.revision): r.id for r in repo.latest_reviews()}
    assert latest == {("case-001", one.revision): "new", ("case-002", two.revision): "other"}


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


# ============================================================================ review workflow


def _approval_rule(pack):
    """A rule whose tier needs approval, read from the pack."""
    return next(r for r in pack.rules.values() if pack.tier(r.tier_id).approval_required)


async def test_high_tier_waits_for_approval_then_applies(pack, store, base_url, repo):
    rule = _approval_rule(pack)
    service = ReviewService(
        make_deps(pack, store, base_url, statuses={rule.rule_id: "FAIL"}), repo, "fake"
    )
    review_id = await service.review(key_of(store, "case-001"), REF)
    detail = service.detail(review_id)
    assert detail.summary.workflow == "AWAITING_APPROVAL" and detail.applied_action is None

    with pytest.raises(ReviewActionError, match="changed"):  # an outdated decision
        service.approve(review_id, "0" * 64, reviewer="ana")
    service.approve(review_id, detail.decision_digest, reviewer="ana", note="Agree.")
    detail = service.detail(review_id)
    assert detail.summary.workflow == "APPROVED"
    assert detail.applied_action["applied_by"] == "ana"
    with pytest.raises(ReviewActionError):  # approvals cannot repeat
        service.approve(review_id, detail.decision_digest, reviewer="bo")
    assert [e["kind"] for e in repo.events(review_id)][-2:] == ["ACTION_APPROVED", "ACTION_APPLIED"]
    with Session(repo.engine) as s:
        sources = s.scalars(select(PrecedentRow.source).where(PrecedentRow.review_id == review_id))
        assert sorted(sources) == ["REVIEWER", "SYSTEM"]


async def test_rejection_records_override_and_reruns_only_reopened_rules(
    pack, store, base_url, repo
):
    rule = _approval_rule(pack)
    deps = make_deps(pack, store, base_url, statuses={rule.rule_id: "FAIL"})
    service = ReviewService(deps, repo, "fake")
    review_id = await service.review(key_of(store, "case-001"), REF)
    before = service.detail(review_id)

    # The reviewer says the rule passes; the re-run's specialist now agrees.
    service.deps = dataclasses.replace(deps, model=FakeReviewModel())
    note = "The cited retest record resolves the fault."
    rerun_id = await service.reject_and_rerun(
        review_id,
        before.decision_digest,
        reviewer="ana",
        note=note,
        failing_rules=[],
        reopen_rules=[rule.rule_id],
    )
    old, new = service.detail(review_id), service.detail(rerun_id)
    assert old.summary.workflow == "REJECTED"
    assert old.override["rerun_review_id"] == rerun_id
    assert old.override["corrected_assessment"] == "COMPLIANT"
    assert new.rerun_of["review_id"] == review_id

    kept = {f["finding_id"] for f in before.findings if f["rule_id"] != rule.rule_id}
    assert kept <= {f["finding_id"] for f in new.findings}  # undisputed findings reused
    assert {t["specialist"] for t in new.tasks} == {specialist_for(rule.capability).name}
    assert new.decision["rule_outcomes"][rule.rule_id]["status"] == "PASS"
    assert new.summary.assessment == "COMPLIANT"
    supervisor_prompts = [m for role, m in service.deps.model.prompts if role == "Case Supervisor"]
    assert any(note in m for m in supervisor_prompts)
    assert new.trajectory[0]["actor"] == "reviewer"


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"note": " "}, "needs a note"),
        ({"failing_rules": ["NOPE"]}, "unknown rules"),
        ({"reopen_rules": []}, "at least one rule"),
    ],
)
async def test_rejection_is_validated(pack, store, base_url, repo, kwargs, error):
    service = ReviewService(make_deps(pack, store, base_url), repo, "fake")
    review_id = await service.review(key_of(store, "case-001"), REF)
    digest = service.detail(review_id).decision_digest
    args = {"note": "n", "failing_rules": [], "reopen_rules": [next(iter(pack.rules))], **kwargs}
    with pytest.raises(ReviewActionError, match=error):
        service.actions.reject(review_id, digest, reviewer="ana", **args)


def test_live_snapshots_reload_after_restart(pack, store, base_url, repo):
    record = {"source_id": "LIVE-abc", "url": "https://www.iso.org/x", "text": "t"}
    repo.save_snapshot(record)
    repo.save_snapshot(record)  # idempotent
    restarted = EvidenceStore()
    ReviewService(make_deps(pack, restarted, base_url), repo, "fake")
    assert restarted.resolve(("case-001", 2), "LIVE-abc", "/text") == (True, "t")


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


# ============================================================================================ app

MAIN = Path(__file__).resolve().parents[1] / "src" / "roboguard" / "app.py"
TIMEOUT = 120
HISTORY_SCRIPT = """
from roboguard import service, views
views.history_page(service.build_runtime())
"""


@pytest.fixture
def ui(tmp_path, monkeypatch):
    """(main app, history page) sharing one temporary database."""
    real_build = service_module.build_runtime
    built = []

    def build_for_test():
        rt = real_build(
            model=FakeReviewModel(),
            model_name="fake",
            database_url=f"sqlite:///{tmp_path / 'ui.db'}",
            embedder=WordCountEmbeddings(),  # offline: tests never call the embeddings API
        )
        built.append(rt)
        return rt

    monkeypatch.setattr(service_module, "build_runtime", build_for_test)
    st.cache_resource.clear()
    history = tmp_path / "history_page.py"
    history.write_text(HISTORY_SCRIPT)
    yield (
        AppTest.from_file(str(MAIN), default_timeout=TIMEOUT),
        AppTest.from_file(str(history), default_timeout=TIMEOUT),
    )
    for rt in built:
        rt.close()
    st.cache_resource.clear()


def _button(app, label):
    return next(b for b in app.button if b.label == label)


def test_review_page_runs_a_case_and_shows_the_decision(ui):
    app, _ = ui
    app.run()
    assert not app.exception
    assert app.title[0].value == "Review a deployment submission"
    assert app.selectbox[0].value[0].startswith("case-")

    _button(app, "Run review").click().run()
    assert not app.exception
    assert any("badge[Compliant]" in m.value for m in app.markdown)
    metrics = {m.label: m.value for m in app.metric}
    assert metrics["Proposed action"] == "RECORD_COMPLIANT"
    assert metrics["Status"] == "Applied"  # compliant: nothing waits for approval
    assert any("only after a reviewer approves" in c.value for c in app.caption)


def test_unsupported_paste_is_rejected(ui):
    app, _ = ui
    app.run()
    app.radio[0].set_value("Paste JSON").run()
    app.text_area[0].input('{"hello": "world"}').run()
    assert not app.exception
    assert any("Unsupported submission" in e.value for e in app.error)
    assert not app.button  # nothing to run


def test_history_lists_past_reviews(ui):
    app, history = ui
    app.run()
    _button(app, "Run review").click().run()
    history.run()
    assert not history.exception
    assert history.title[0].value == "Review history"
    assert len(history.dataframe) == 1 and len(history.dataframe[0].value) == 1


QUEUE_SCRIPT = """
from roboguard import service, views
views.queue_page(service.build_runtime())
"""


def test_queue_lists_every_case_and_shows_a_reviewed_case_status(ui, tmp_path):
    app, _ = ui
    queue_file = tmp_path / "queue_page.py"
    queue_file.write_text(QUEUE_SCRIPT)
    queue = AppTest.from_file(str(queue_file), default_timeout=TIMEOUT)
    queue.run()
    assert not queue.exception
    assert queue.title[0].value == "Case queue"
    table = queue.dataframe[0].value
    assert len(table) > 100 and set(table["status"]) == {"Not reviewed"}

    app.run()
    _button(app, "Run review").click().run()  # reviews the first dataset case
    queue.run()
    statuses = queue.dataframe[0].value["status"]
    assert not queue.exception
    assert (statuses != "Not reviewed").sum() == 1  # that case now shows its review status


def test_access_code_gates_running_and_uploading(ui, monkeypatch):
    app, history = ui
    monkeypatch.setattr(service_module.config, "ACCESS_CODE", "open-sesame")
    app.run()
    assert _button(app, "Run review").disabled
    assert app.radio[0].options == ["Dataset case"]  # no upload or paste
    app.text_input[0].input("wrong")  # type and submit in one step, as in a browser
    _button(app, "Unlock").click().run()
    assert any("Incorrect access code" in e.value for e in app.error)
    assert _button(app, "Run review").disabled
    app.text_input[0].input("open-sesame")
    _button(app, "Unlock").click().run()
    assert not app.exception
    assert not _button(app, "Run review").disabled
    assert not any(b.label == "Unlock" for b in app.button)
    assert app.radio[0].options == ["Dataset case", "Upload JSON", "Paste JSON"]
    history.run()  # history needs no code
    assert not history.exception and history.title[0].value == "Review history"


def test_startup_failure_shows_a_configuration_page(monkeypatch):
    def fail():
        raise PolicyError("indoor-amr-deployment-readiness 1.1.0 is a draft")

    monkeypatch.setattr(service_module, "build_runtime", fail)
    st.cache_resource.clear()
    at = AppTest.from_file(str(MAIN), default_timeout=TIMEOUT).run()
    assert not at.exception
    assert at.title[0].value == "RoboGuard is not configured correctly"
    assert any("ROBOGUARD_ALLOW_DRAFT_POLICY" in i.value for i in at.info)
    st.cache_resource.clear()


def test_deploy_mode_refuses_ephemeral_sqlite(monkeypatch, tmp_path):
    monkeypatch.setattr(service_module.config, "ENV", "deploy")
    with pytest.raises(service_module.ConfigurationError, match="ROBOGUARD_DATABASE_URL"):
        service_module.build_runtime(
            model=FakeReviewModel(), database_url=f"sqlite:///{tmp_path}/x.db"
        )


def _labelled(widgets, label):
    return next(w for w in widgets if w.label == label)


def test_reviewer_can_reject_and_see_the_rerun(ui):
    app, history = ui
    app.run()
    _button(app, "Run review").click().run()
    assert "Applied" in {m.value for m in app.metric}  # compliant: applied at once

    _labelled(app.text_input, "Your name").input("ana")
    _labelled(app.text_area, "What is wrong (required)").input("The robot model is ambiguous.")
    failing = _labelled(app.multiselect, "Rules that actually fail")
    failing.set_value([failing.options[0]])
    _button(app, "Reject and re-run").click().run()
    assert not app.exception
    assert any("Rejection recorded" in s.value for s in app.success)
    assert any("Re-run of review" in i.value for i in app.info)

    # The re-run found the rule passing, but the reviewer's override (a precedent for the
    # same case) disagrees, so the new decision must wait for approval, not auto-apply.
    assert any("reviewer" in t.value.lower() for t in app.text if "review is required" in t.value)
    history.run()
    workflows = [row["workflow"] for row in history.dataframe[0].value.to_dict("records")]
    assert sorted(workflows) == ["Awaiting approval", "Rejected"]

    # In the queue the case shows its newest review (the re-run), not the rejected one.
    queue_file = Path(history._script_path).with_name("queue_page.py")
    queue_file.write_text(QUEUE_SCRIPT)
    queue = AppTest.from_file(str(queue_file), default_timeout=TIMEOUT).run()
    statuses = set(queue.dataframe[0].value["status"])
    assert "Awaiting approval" in statuses and "Rejected" not in statuses
