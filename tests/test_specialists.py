"""Specialist framework tests: subjects, capability registry, prompts, output schemas and
the runner end to end with a scripted model against the real MCP server.

Rule IDs are read from the pack, never hardcoded, so these tests survive policy changes.
"""

from datetime import date
from typing import Any

import pytest
from conftest import MCP_SECRET
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field, ValidationError

from roboguard.capabilities import CapabilityError, CapabilityRegistry
from roboguard.contracts import CaseContext, InvestigationTask, Obligation
from roboguard.evidence.subjects import enumerate_subjects
from roboguard.mcp.credentials import TokenIssuer
from roboguard.policy import PolicyRegistry
from roboguard.specialists.catalog import INTAKE, INTEGRITY, SPECIALISTS, SpecialistSpec
from roboguard.specialists.middleware import NUDGE_NAME
from roboguard.specialists.prompts import system_prompt, task_message
from roboguard.specialists.runner import accept_evaluations, assigned_rules, run_specialist
from roboguard.specialists.schemas import ManifestOutput, SpecialistOutput, task_schema

CASE = "case-001"


@pytest.fixture(scope="module")
def pack():
    return PolicyRegistry().load("indoor-amr-deployment-readiness", "1.1.0", allow_draft=True)


@pytest.fixture(scope="module")
def case(store):
    return store.case(next(k for k in store.case_keys() if k[0] == CASE))


@pytest.fixture(scope="module")
def catalog(case):
    return enumerate_subjects(case.raw["content"])


@pytest.fixture(scope="module")
def context(pack, case):
    return CaseContext(
        case_id=case.case_id,
        revision=case.revision,
        policy_id=pack.policy_id,
        policy_version=pack.version,
        policy_profile=pack.profile,
        policy_sha256=pack.sha256,
        reference_date=date(2026, 11, 27),
        evidence_snapshot_id=case.snapshot_id,
    )


def make_task(pack, spec: SpecialistSpec, task_id="t1") -> InvestigationTask:
    capability = sorted(spec.capabilities)[0]
    return InvestigationTask(
        task_id=task_id,
        capability=capability,
        rule_ids=tuple(r.rule_id for r in pack.rules_for_capability(capability)),
        question="Evaluate the assigned rules.",
    )


# ============================================================================ subjects


def test_subject_catalog_is_structural_and_unique(case):
    content = case.raw["content"]
    ids = [s.subject_id for s in enumerate_subjects(content)]
    assert len(ids) == len(set(ids))
    assert {"submission", "configuration"} <= set(ids)
    assert sum(i.startswith("claim:") for i in ids) == len(content["claims"])
    assert sum(i.startswith("report:") for i in ids) == len(content["cited_reports"])
    assert "plan:route_elements" not in ids  # collections are enumerated per element


# ============================================================================ capability registry


def test_registry_covers_every_capability_of_the_real_pack(pack):
    CapabilityRegistry().validate(pack)


def test_registry_fails_closed_on_missing_capability(pack):
    partial = [s for s in SPECIALISTS if s is not INTEGRITY]
    with pytest.raises(CapabilityError, match="no specialist implements"):
        CapabilityRegistry(partial).validate(pack)


def test_registry_fails_closed_on_unsupported_major(pack):
    old = [
        SpecialistSpec(**{**s.__dict__, "supported_policies": {pack.policy_id: frozenset({0})}})
        for s in SPECIALISTS
    ]
    with pytest.raises(CapabilityError, match="do not support"):
        CapabilityRegistry(old).validate(pack)


def test_registry_rejects_duplicate_capability():
    with pytest.raises(CapabilityError, match="registered twice"):
        CapabilityRegistry([INTAKE, SpecialistSpec(**{**INTAKE.__dict__, "name": "intake2"})])


# ============================================================================ prompts


def test_system_prompt_contains_only_assigned_rules(pack):
    rules = assigned_rules(INTEGRITY, make_task(pack, INTEGRITY), pack)
    prompt = system_prompt(INTEGRITY, pack, rules)
    for rule in pack.rules.values():
        assert (rule.requirement in prompt) == (rule in rules), rule.rule_id
    assert "calling the SpecialistOutput tool" in prompt
    assert "Rule index" not in prompt


def test_manifest_prompt_has_rule_index_and_no_rule_bodies(pack):
    rules = assigned_rules(INTAKE, make_task(pack, INTAKE), pack)
    prompt = system_prompt(INTAKE, pack, rules, manifest=True)
    assert "Rule index" in prompt and "calling the ManifestOutput tool" in prompt
    assert all(rid in prompt for rid in pack.rules)
    assert not any(r.requirement in prompt for r in pack.rules.values())
    evaluation = system_prompt(INTAKE, pack, rules)
    assert "Rule index" not in evaluation and "calling the SpecialistOutput tool" in evaluation


def test_task_message_lists_required_pairs_and_reference_date(pack, context, catalog):
    task = make_task(pack, INTEGRITY)
    obligations = [Obligation(rule_id=task.rule_ids[0], subject_id="submission")]
    msg = task_message(task, context, catalog, obligations)
    assert f"- {task.rule_ids[0]} / submission" in msg
    assert "2026-11-27" in msg
    assert "determine the relevant subjects" not in msg


def test_assigned_rules_rejects_foreign_capability(pack):
    task = make_task(pack, INTAKE)
    with pytest.raises(ValueError, match="does not implement"):
        assigned_rules(INTEGRITY, task, pack)


# ============================================================================ output schemas

EV = {"artifact": "submission", "pointer": "/content"}


def _eval(rule_id, subject_id="submission", status="PASS", **kw):
    return {"rule_id": rule_id, "subject_id": subject_id, "status": status, "rationale": "r",
            "evidence": [EV], **kw}  # fmt: skip


def test_task_schema_returns_every_problem_to_the_model():
    schema = task_schema(
        SpecialistOutput,
        rule_ids=["A"],
        subject_ids=["submission", "claim:0"],
        required_pairs=[("A", "submission"), ("A", "claim:0")],
        manifest_rule_ids=None,
        report_pointers={"case:report:01": "/content/cited_reports/0"},
    )
    assert schema.__name__ == "SpecialistOutput"  # the response tool keeps its name
    with pytest.raises(ValidationError) as e:
        schema.model_validate(
            {
                "evaluations": [
                    _eval("B"),
                    _eval("A", "claim:9"),
                    _eval("A", status="FAIL", evidence=[]),
                    _eval("A", status="FAIL", evidence=[]),
                    _eval(
                        "A",
                        "claim:0",
                        evidence=[{"artifact": "case:report:01", "pointer": "/record/findings"}],
                    ),
                    _eval(
                        "A",
                        "claim:0",
                        evidence=[{"artifact": "claim:0", "pointer": "/content/claims/0"}],
                    ),
                ]
            }
        )
    msg = str(e.value)
    for expected in (
        "rule_id not assigned to you: B",
        "subject_id not in the catalog: claim:9",
        "duplicate evaluations: A/claim:0, A/submission",
        "A/submission is FAIL but cites no evidence",
        "A/claim:0 cites submitted report case:report:01 directly; cite it as artifact "
        "'submission' with a pointer under /content/cited_reports/0",
        "uses subject_id 'claim:0' as an artifact",
    ):
        assert expected in msg
    ok = {"evaluations": [_eval("A"), _eval("A", "claim:0", "FAIL", evidence=[],
                                            inspected_scope=["x"])]}  # fmt: skip
    schema.model_validate(ok)


def test_manifest_schema_requires_complete_manifest():
    schema = task_schema(
        ManifestOutput,
        rule_ids=["A"],
        subject_ids=["submission"],
        required_pairs=None,
        manifest_rule_ids=["A", "B"],
    )
    entry = {"rule_id": "A", "applicability": "APPLICABLE", "subject_ids": [],
             "justification": "j"}  # fmt: skip
    with pytest.raises(ValidationError) as e:
        schema.model_validate({"manifest": [entry, entry]})
    assert "manifest is missing rules: B" in str(e.value)
    assert "manifest A is APPLICABLE but lists no subjects" in str(e.value)
    assert "manifest lists rules more than once: A" in str(e.value)


def test_post_hoc_acceptance_binds_identity_and_reports_missing(pack, context, catalog):
    task = make_task(pack, INTEGRITY)
    rid = task.rule_ids[0]
    required = [Obligation(rule_id=rid, subject_id="submission"),
                Obligation(rule_id=rid, subject_id="configuration")]  # fmt: skip
    output = SpecialistOutput.model_validate({"evaluations": [_eval(rid), _eval("ZZ")]})
    findings, rejected, missing = accept_evaluations(
        output, task, context, INTEGRITY, catalog, required
    )
    (f,) = findings
    assert (f.agent, f.task_id, f.case_id, f.policy_version) == (
        "integrity",
        "t1",
        context.case_id,
        context.policy_version,
    )
    assert [r.reason for r in rejected] == ["rule not assigned to this task"]
    assert [o.subject_id for o in missing] == ["configuration"]


# ============================================================================ runner


class ScriptedModel(BaseChatModel):
    """Replays fixed AI messages and records every prompt it receives."""

    script: list[AIMessage]
    received: list[list[Any]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.received.append(list(messages))
        if len(self.received) > len(self.script):
            raise RuntimeError("script exhausted")
        return ChatResult(generations=[ChatGeneration(message=self.script[len(self.received) - 1])])


def call(name: str, args: dict, i: int = 0) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"c{i}"}])


def respond(evaluations: list[dict], i: int = 9) -> AIMessage:
    return call("SpecialistOutput", {"evaluations": evaluations}, i)


async def _run(pack, context, catalog, base_url, script, **kw):
    model = ScriptedModel(script=script)
    run = await run_specialist(
        INTEGRITY,
        make_task(pack, INTEGRITY),
        context,
        pack,
        catalog=catalog,
        model=model,
        issuer=TokenIssuer(MCP_SECRET),
        mcp_url=base_url,
        **kw,
    )
    return run, model


@pytest.mark.anyio
async def test_runner_happy_path_through_real_mcp(pack, context, catalog, base_url):
    rid = make_task(pack, INTEGRITY).rule_ids[0]
    run, model = await _run(
        pack, context, catalog, base_url, [call("get_case", {}), respond([_eval(rid)])]
    )
    assert run.error is None and run.tool_calls == 1
    (f,) = run.findings
    assert (f.rule_id, f.subject_id, f.agent) == (rid, "submission", "integrity")
    tool_result = model.received[1][-1]  # the get_case result fed back to the model
    assert '"outcome": "FOUND"' in tool_result.content


@pytest.mark.anyio
async def test_invalid_response_is_returned_to_model_for_correction(
    pack, context, catalog, base_url
):
    rid = make_task(pack, INTEGRITY).rule_ids[0]
    script = [respond([_eval(rid, "claim:999")], 1), respond([_eval(rid)], 2)]
    run, model = await _run(pack, context, catalog, base_url, script)
    assert run.error is None and len(run.findings) == 1
    assert "subject_id not in the catalog: claim:999" in model.received[1][-1].content


@pytest.mark.anyio
async def test_only_the_latest_failed_response_stays_in_context(pack, context, catalog, base_url):
    rid = make_task(pack, INTEGRITY).rule_ids[0]
    bad = [_eval(rid, "claim:999")]
    script = [respond(bad, 1), respond(bad, 2), respond([_eval(rid)], 3)]
    run, model = await _run(pack, context, catalog, base_url, script)
    assert run.error is None and len(run.findings) == 1
    third_prompt = model.received[2]
    attempts = [m for m in third_prompt if isinstance(m, AIMessage) and m.tool_calls]
    assert [m.tool_calls[0]["id"] for m in attempts] == ["c2"]  # c1 and its error pruned


@pytest.mark.anyio
async def test_narrative_answer_is_discarded_and_model_nudged(pack, context, catalog, base_url):
    rid = make_task(pack, INTEGRITY).rule_ids[0]
    script = [AIMessage(content="Let me analyse each rule in prose..."), respond([_eval(rid)])]
    run, model = await _run(pack, context, catalog, base_url, script)
    assert run.error is None and len(run.findings) == 1
    assert run.model_calls == 2  # the discarded narrative still counts
    second_prompt = model.received[1]
    assert isinstance(second_prompt[-1], HumanMessage) and second_prompt[-1].name == NUDGE_NAME
    assert not any("analyse each rule" in str(m.content) for m in second_prompt)


@pytest.mark.anyio
async def test_persistent_narration_ends_as_an_error_not_a_crash(pack, context, catalog, base_url):
    script = [AIMessage(content=f"prose {i}") for i in range(3)]
    run, _ = await _run(pack, context, catalog, base_url, script)
    assert run.findings == () and "without the structured response" in run.error


@pytest.mark.anyio
async def test_model_failure_is_returned_as_error(pack, context, catalog, base_url):
    run, _ = await _run(pack, context, catalog, base_url, script=[])
    assert run.error and "script exhausted" in run.error


def test_rate_limiter_spaces_requests():
    from roboguard.llm import chat_model, rate_limiter

    assert rate_limiter(0) is None
    limiter = rate_limiter(14)
    assert abs(limiter.requests_per_second - 14 / 60) < 1e-9 and limiter.max_bucket_size == 1
    assert chat_model("ollama:qwen3.5:9b", requests_per_minute=30).rate_limiter is not None
