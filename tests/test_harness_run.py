"""Baseline and run script, offline: fake chat models, the real corpus, policy and workflow."""

from datetime import date
from types import SimpleNamespace

import pytest
from fakes import FakeReviewModel, WordCountEmbeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from roboguard.contracts import Assessment, RuleStatus
from roboguard.harness import baseline, run
from roboguard.harness.results import RunRow, read_rows
from roboguard.policy import load_policy

pytestmark = pytest.mark.anyio

DAY = date(2026, 11, 27)


@pytest.fixture(scope="module")
def pack():
    return load_policy("indoor-amr-deployment-readiness", "1.1.0", allow_draft=True)


class FakeBaselineModel(BaseChatModel):
    """Answers the baseline's structured-output call with fixed arguments and token usage."""

    answer: dict
    seen: list[str] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "fake-baseline"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.seen.append(next(m.content for m in messages if isinstance(m, HumanMessage)))
        message = AIMessage(
            content="",
            tool_calls=[{"name": "BaselineAnswer", "args": self.answer, "id": "1"}],
            usage_metadata={"input_tokens": 900, "output_tokens": 100, "total_tokens": 1000},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


# --------------------------------------------------------------------------- baseline


async def test_baseline_returns_verdict_rules_and_tokens(pack, store):
    model = FakeBaselineModel(
        answer={"verdict": "T4", "rules_broken": ["R4.3", "R2.1", "R9.9"], "rationale": "r"}
    )
    content = store.content(next(k for k in store.case_keys() if k[0] == "case-101"))
    policy = baseline.policy_text(pack.policy_id, pack.version)
    result = await baseline.review(model, policy, content, set(pack.rules), DAY)
    assert result.verdict == "T4"
    assert result.rules == ("R2.1", "R4.3")  # unknown rule IDs dropped, sorted
    assert result.tokens == 1000
    assert content["submission_id"] in model.seen[0]  # the full case reaches the model


def test_baseline_prompt_holds_the_full_policy_but_no_labels(pack):
    policy = baseline.policy_text(pack.policy_id, pack.version)
    messages = baseline.build_messages(policy, {"robot": {"model": "X"}}, DAY)
    system = messages[0].content
    assert policy in system
    everything = system + messages[1].content
    for label_field in ("seeded_tier", "seeded_rules", "labeler_a", "Both labelers agreed"):
        assert label_field not in everything
    assert "Review date: 2026-11-27" in messages[1].content  # same day RoboGuard judges by


# --------------------------------------------------------------------------- verdict mapping


def decision(statuses, assessment, tier=None, reviewer=False):
    outcomes = {r: SimpleNamespace(status=RuleStatus(s)) for r, s in statuses.items()}
    return SimpleNamespace(
        rule_outcomes=outcomes,
        assessment=assessment,
        highest_tier=tier,
        requires_human_review=reviewer,
    )


def test_failing_rules_become_the_verdict(pack):
    d = decision({"R2.2": "FAIL", "R4.3": "FAIL", "R1.1": "PASS"}, Assessment.VIOLATIONS_FOUND,
                 tier="T4", reviewer=True)  # fmt: skip
    assert run.verdict_from_decision(d, pack) == run.Outcome("T4", ("R2.2", "R4.3"), True)


def test_compliant_is_none_and_unsettled_is_unclear(pack):
    assert run.verdict_from_decision(
        decision({"R1.1": "PASS"}, Assessment.COMPLIANT), pack
    ) == run.Outcome("none", (), False)
    assert run.verdict_from_decision(
        decision({"R3.3": "UNKNOWN"}, Assessment.UNRESOLVED, reviewer=True), pack
    ) == run.Outcome("unclear", (), True)


def test_tier_is_derived_from_the_failing_rules_when_missing(pack):
    d = decision({"R1.1": "FAIL", "R3.1": "FAIL"}, Assessment.INCOMPLETE, reviewer=True)
    assert run.verdict_from_decision(d, pack).verdict == "T3"


# --------------------------------------------------------------------------- outages and resume


def test_outage_counts_only_when_it_left_the_case_unsettled():
    quota = ["ResourceExhausted: 429 RESOURCE_EXHAUSTED quota"]
    settled = {"decision": SimpleNamespace(assessment=Assessment.VIOLATIONS_FOUND)}
    unsettled = {"decision": SimpleNamespace(assessment=Assessment.INCOMPLETE)}
    assert run.outage_reason(settled, quota) == ""  # a retry recovered; the decision stands
    assert "429" in run.outage_reason(unsettled, quota)
    assert "429" in run.outage_reason({"decision": None}, quota)
    assert run.outage_reason(unsettled, ["ValueError: bad JSON"]) == ""  # a bug, not an outage


def test_token_usage_falls_back_to_input_plus_output():
    assert run.usage_tokens({"total_tokens": 7}) == 7
    assert run.usage_tokens({"input_tokens": 5, "output_tokens": 2}) == 7
    assert run.usage_tokens({}) == 0


def test_runs_to_do_skips_saved_runs_and_reruns_only_outages():
    def row(case, n, verdict, error=""):
        return RunRow(case, "baseline", n, "m", verdict, (), False, 0, 1.0, error)

    saved = [row("a", 1, "none"), row("b", 1, "error", "429 quota"), row("c", 1, "error", "bug")]
    ids = ["a", "b", "c"]
    assert run.runs_to_do(saved, "baseline", ids, 1, rerun_outages=False) == []
    assert run.runs_to_do(saved, "baseline", ids, 1, rerun_outages=True) == [("b", 1)]
    assert run.runs_to_do(saved, "roboguard", ids, 1, rerun_outages=False) == [
        ("a", 1), ("b", 1), ("c", 1)
    ]  # fmt: skip


def test_golden_case_ids_reads_only_ids(tmp_path):
    path = tmp_path / "golden.csv"
    path.write_text("case_id,labeler_a,labeler_b,final,notes\ncase-002,x,y,none,\n")
    assert run.golden_case_ids(path) == ["case-002"]


# --------------------------------------------------------------------------- end to end


async def test_baseline_runs_are_saved_and_failures_recorded(monkeypatch, tmp_path):
    made = []

    def model():
        made.append(1)
        return FakeBaselineModel(answer={"verdict": "none", "rules_broken": [], "rationale": "ok"})

    monkeypatch.setattr(run, "chat_model", model)
    out = tmp_path / "runs.csv"
    await run._run_system("baseline", ["case-002", "case-404"], 1, out, False)
    rows = {r.case_id: r for r in read_rows(out)}
    assert rows["case-002"].verdict == "none" and rows["case-002"].tokens == 1000
    assert rows["case-404"].verdict == "error" and "not in the corpus" in rows["case-404"].error
    assert len(made) == 1  # one shared model, so its rate limiter covers every call


async def test_run_loop_stops_after_consecutive_outages_and_resumes(tmp_path):
    calls = []

    async def rate_limited(case_id):
        calls.append(case_id)
        raise RuntimeError("429 RESOURCE_EXHAUSTED")

    out = tmp_path / "runs.csv"
    ids = ["a", "b", "c", "d"]
    await run._run_all("baseline", rate_limited, ids, 1, out, False, max_outages=2)
    assert calls == ["a", "b"]  # stopped instead of writing an error for every case

    async def recovered(case_id):
        return run.Outcome("none", (), False), 10

    await run._run_all("baseline", recovered, ids, 1, out, True, max_outages=2)
    rows = read_rows(out)
    assert [(r.case_id, r.verdict) for r in rows] == [(c, "none") for c in ids]


async def test_roboguard_runs_the_full_workflow_and_saves_a_row(monkeypatch, tmp_path):
    monkeypatch.setattr(run, "chat_model", lambda: FakeReviewModel())
    monkeypatch.setattr(run, "embedding_model", lambda: WordCountEmbeddings())
    out = tmp_path / "runs.csv"
    await run._run_system("roboguard", ["case-002"], 2, out, False)
    rows = read_rows(out)
    assert [(r.case_id, r.run) for r in rows] == [("case-002", 1), ("case-002", 2)]
    assert all(r.system == "roboguard" and r.verdict in ("none", "unclear") for r in rows)
    assert all(r.seconds > 0 for r in rows)
