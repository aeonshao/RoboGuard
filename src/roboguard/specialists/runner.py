"""Run one specialist on one investigation task.

Architecture placement: "Evidence specialists" execution, invoked by the Workflow
manager (one call per InvestigationTask). The runner:
    1. checks the task only assigns rules this specialist serves,
    2. issues a task-scoped MCP token and loads exactly the role's tools,
    3. runs a LangChain agent under model- and tool-call budgets with schema-enforced output,
    4. converts evaluations to Findings, binding identity and pins server-side, and records
       every rejected evaluation and every required pair left unanswered.
The runner never raises for model or tool failures; they are returned in `error` so the
workflow can record an incomplete investigation instead of crashing. The exception is a
provider configuration error (e.g. an invalid API key), which no retry can fix: it raises
ModelConfigurationError and the review fails at once.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware
from langchain.agents.structured_output import ToolStrategy
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, ConfigDict, ValidationError

from roboguard.contracts import (
    CaseContext,
    EvidenceRef,
    Finding,
    InvestigationTask,
    Obligation,
    Rule,
)
from roboguard.evidence.subjects import Subject
from roboguard.llm import raise_if_configuration_error
from roboguard.mcp.app import endpoint
from roboguard.mcp.credentials import TokenIssuer
from roboguard.mcp.permissions import ROLE_SERVER, Server
from roboguard.policy import PolicyPack
from roboguard.specialists.catalog import SpecialistSpec
from roboguard.specialists.mcp_tools import ToolObservation, mcp_tools
from roboguard.specialists.middleware import (
    KeepLatestFailedResponse,
    RequireStructuredResponse,
)
from roboguard.specialists.prompts import system_prompt, task_message
from roboguard.specialists.schemas import (
    ManifestOutput,
    RuleApplicability,
    SpecialistOutput,
    task_schema,
)


@dataclass(frozen=True)
class Budget:
    """Per-task limits. Tool calls beyond the limit are refused and the model must answer
    with what it has; model calls beyond the limit end the task as incomplete."""

    model_calls: int = 16
    tool_calls: int = 30


class _Usage(AsyncCallbackHandler):
    """Counts every model and tool call as it happens (message history can be pruned)."""

    def __init__(self, tool_names: set[str]) -> None:
        self.tool_names = tool_names
        self.model_calls = self.tool_calls = self.tokens = 0

    async def on_chat_model_start(self, serialized, messages, **kwargs) -> None:
        self.model_calls += 1

    async def on_llm_end(self, response, **kwargs) -> None:
        for gen in (g for batch in response.generations for g in batch):
            usage = getattr(getattr(gen, "message", None), "usage_metadata", None) or {}
            self.tokens += usage.get("total_tokens", 0)

    async def on_tool_start(self, serialized, input_str, **kwargs) -> None:
        if (serialized or {}).get("name") in self.tool_names:
            self.tool_calls += 1


class Rejection(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule_id: str
    subject_id: str | None
    reason: str


class SpecialistRun(BaseModel):
    """Everything the Workflow manager needs from one task, success or not."""

    model_config = ConfigDict(frozen=True)

    task_id: str
    specialist: str
    findings: tuple[Finding, ...] = ()
    rejected: tuple[Rejection, ...] = ()
    missing: tuple[Obligation, ...] = ()
    manifest: tuple[RuleApplicability, ...] = ()
    observations: tuple[ToolObservation, ...] = ()
    model_calls: int = 0
    tool_calls: int = 0
    tokens: int = 0
    error: str | None = None


def _counts(usage: _Usage) -> dict[str, int]:
    return {
        "model_calls": usage.model_calls,
        "tool_calls": usage.tool_calls,
        "tokens": usage.tokens,
    }


def _no_response_reason(messages: list, model_calls: int, budget: Budget) -> str:
    last = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
    if last is None:
        return "model produced no message"
    if model_calls >= budget.model_calls:
        return f"model-call budget ({budget.model_calls}) exhausted before a response"
    text = last.text if isinstance(last.text, str) else str(last.content)
    meta = last.response_metadata or {}
    stop = meta.get("done_reason") or meta.get("finish_reason") or "unknown"
    reasoning = len(str(last.additional_kwargs.get("reasoning_content", "")))
    tokens = (last.usage_metadata or {}).get("total_tokens")
    return (
        f"model stopped without the structured response (stop={stop}, tokens={tokens}, "
        f"reasoning_chars={reasoning}); last message: {text[:300]!r}"
    )


def assigned_rules(spec: SpecialistSpec, task: InvestigationTask, pack: PolicyPack) -> list[Rule]:
    """Rules of the task, after checking the specialist may evaluate them. A mismatch is a
    workflow bug, so it raises instead of being returned as a run error."""
    if not spec.supports(pack.policy_id, pack.version):
        raise ValueError(f"{spec.name} does not support {pack.policy_id} {pack.version}")
    if task.capability not in spec.capabilities:
        raise ValueError(f"{spec.name} does not implement {task.capability}")
    rules = []
    for rid in task.rule_ids:
        rule = pack.rules.get(rid)
        if rule is None or rule.capability not in spec.capabilities:
            raise ValueError(f"{spec.name} cannot evaluate rule {rid!r}")
        rules.append(rule)
    return rules


async def run_specialist(
    spec: SpecialistSpec,
    task: InvestigationTask,
    context: CaseContext,
    pack: PolicyPack,
    *,
    catalog: Sequence[Subject],
    model: BaseChatModel,
    issuer: TokenIssuer,
    mcp_url: str,
    obligations: Sequence[Obligation] | None = None,
    prior_findings: Sequence[Finding] = (),
    notes: Sequence[str] = (),
    build_manifest: bool = False,
    budget: Budget = Budget(),
) -> SpecialistRun:
    """notes: task data prepared by the Workflow manager (e.g. claim descriptors for a
    specialist without case access); rendered to the model as untrusted text.
    build_manifest: run the manifest task (only for the specialist that builds manifests)."""
    rules = assigned_rules(spec, task, pack)
    if build_manifest and not spec.builds_manifest:
        raise ValueError(f"{spec.name} does not build manifests")
    run = SpecialistRun(task_id=task.task_id, specialist=spec.name)

    token = issuer.issue(spec.role, context.case_id, context.revision, task.task_id)
    url = endpoint(mcp_url, external=ROLE_SERVER[spec.role] is Server.EXTERNAL)
    report_pointers = {
        c.subject_id.removeprefix("report:"): c.pointer for c in catalog if c.kind == "report"
    }
    base = ManifestOutput if build_manifest else SpecialistOutput
    schema = task_schema(
        base,
        rule_ids=task.rule_ids,
        subject_ids=[c.subject_id for c in catalog],
        required_pairs=[(o.rule_id, o.subject_id) for o in obligations] if obligations else None,
        report_pointers=report_pointers,
        manifest_rule_ids=list(pack.rules) if build_manifest else None,
    )
    message = task_message(task, context, catalog, obligations, prior_findings, notes)
    usage = _Usage(set())
    log: list[ToolObservation] = []
    try:
        async with mcp_tools(url, token, log) as tools:
            usage.tool_names = {t.name for t in tools}
            agent = create_agent(
                model,
                tools=tools,
                system_prompt=system_prompt(spec, pack, rules, manifest=build_manifest),
                response_format=ToolStrategy(schema, handle_errors=True),
                middleware=[
                    ModelCallLimitMiddleware(run_limit=budget.model_calls, exit_behavior="end"),
                    ToolCallLimitMiddleware(run_limit=budget.tool_calls, exit_behavior="continue"),
                    RequireStructuredResponse(base.__name__),
                    KeepLatestFailedResponse(base.__name__),
                ],
            )
            state = await agent.ainvoke(
                {"messages": [HumanMessage(message)]}, config={"callbacks": [usage]}
            )
    except Exception as e:  # model, transport or tool failure: an incomplete task
        raise_if_configuration_error(e)
        error = f"{type(e).__name__}: {e}"
        return run.model_copy(update={"error": error, "observations": tuple(log), **_counts(usage)})

    messages = state.get("messages", [])
    run = run.model_copy(update={"observations": tuple(log), **_counts(usage)})
    output = state.get("structured_response")
    if isinstance(output, ManifestOutput):
        manifest, rejected = accept_manifest(output, pack, catalog)
        return run.model_copy(update={"manifest": manifest, "rejected": rejected})
    if isinstance(output, SpecialistOutput):
        findings, rejected, missing = accept_evaluations(
            output, task, context, spec, catalog, obligations
        )
        return run.model_copy(
            update={"findings": findings, "rejected": rejected, "missing": missing}
        )
    reason = _no_response_reason(messages, usage.model_calls, budget)
    return run.model_copy(update={"error": reason})


def accept_evaluations(
    output: SpecialistOutput,
    task: InvestigationTask,
    context: CaseContext,
    spec: SpecialistSpec,
    catalog: Sequence[Subject],
    obligations: Sequence[Obligation] | None,
) -> tuple[tuple[Finding, ...], tuple[Rejection, ...], tuple[Obligation, ...]]:
    subjects = {s.subject_id for s in catalog}
    required = {(o.rule_id, o.subject_id) for o in obligations} if obligations else None
    findings: list[Finding] = []
    rejected: list[Rejection] = []
    seen: set[tuple[str, str]] = set()
    for ev in output.evaluations:
        key = (ev.rule_id, ev.subject_id)
        reason = (
            "rule not assigned to this task"
            if ev.rule_id not in task.rule_ids
            else "subject_id not in catalog"
            if ev.subject_id not in subjects
            else "pair not requested"
            if required is not None and key not in required
            else "duplicate evaluation"
            if key in seen
            else None
        )
        if reason is None:
            try:
                findings.append(
                    Finding(
                        finding_id=f"{task.task_id}:{ev.rule_id}:{ev.subject_id}",
                        policy_id=context.policy_id,
                        policy_version=context.policy_version,
                        case_id=context.case_id,
                        revision=context.revision,
                        rule_id=ev.rule_id,
                        subject_id=ev.subject_id,
                        status=ev.status,
                        rationale=ev.rationale,
                        evidence=tuple(
                            EvidenceRef(artifact=c.artifact, locator=c.pointer) for c in ev.evidence
                        ),
                        inspected_scope=tuple(ev.inspected_scope),
                        requested_evidence=tuple(ev.requested_evidence),
                        task_id=task.task_id,
                        agent=spec.name,
                    )
                )
                seen.add(key)
                continue
            except ValidationError as e:
                reason = e.errors()[0]["msg"]
        rejected.append(Rejection(rule_id=ev.rule_id, subject_id=ev.subject_id, reason=reason))
    missing = (
        tuple(o for o in obligations if (o.rule_id, o.subject_id) not in seen)
        if obligations
        else ()
    )
    return tuple(findings), tuple(rejected), missing


def accept_manifest(
    output: ManifestOutput, pack: PolicyPack, catalog: Sequence[Subject]
) -> tuple[tuple[RuleApplicability, ...], tuple[Rejection, ...]]:
    """Keep manifest entries for known rules, dropping unknown subjects with a rejection.
    Rules the manifest omits are left for the Workflow manager to treat as undetermined."""
    subjects = {s.subject_id for s in catalog}
    kept: dict[str, RuleApplicability] = {}
    rejected: list[Rejection] = []
    for entry in output.manifest:
        if entry.rule_id not in pack.rules or entry.rule_id in kept:
            reason = "unknown rule" if entry.rule_id not in pack.rules else "duplicate entry"
            rejected.append(Rejection(rule_id=entry.rule_id, subject_id=None, reason=reason))
            continue
        bad = [s for s in entry.subject_ids if s not in subjects]
        rejected += [
            Rejection(rule_id=entry.rule_id, subject_id=s, reason="manifest subject not in catalog")
            for s in bad
        ]
        kept[entry.rule_id] = entry.model_copy(
            update={"subject_ids": [s for s in entry.subject_ids if s in subjects]}
        )
    return tuple(kept.values()), tuple(rejected)
