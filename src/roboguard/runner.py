"""Runs one specialist on one investigation task.

Issues a task-scoped MCP token, loads the role's tools through a thin FastMCP bridge,
runs a LangChain agent under call budgets with schema-enforced output, and converts the
answer into Findings with identity bound server-side. Model failures come back as errors,
except provider misconfiguration, which fails the review at once.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastmcp import Client
from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ToolCallLimitMiddleware,
    hook_config,
)
from langchain.agents.structured_output import ToolStrategy
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict, ValidationError

from roboguard.contracts import (
    CaseContext,
    EvidenceRef,
    Finding,
    InvestigationTask,
    Obligation,
    Rule,
)
from roboguard.evidence import Subject
from roboguard.llm import raise_if_configuration_error
from roboguard.mcp_auth import ROLE_SERVER, Server, TokenIssuer
from roboguard.mcp_server import endpoint
from roboguard.policy import PolicyPack
from roboguard.schemas import ManifestOutput, RuleApplicability, SpecialistOutput, task_schema
from roboguard.specialists import SpecialistSpec, system_prompt, task_message

# ================================================================================ MCP tool bridge

TOOL_TIMEOUT_S = 60


class ToolObservation(BaseModel):
    """What one tool call returned, as recorded for the Finding validator."""

    model_config = ConfigDict(frozen=True)

    tool: str
    outcome: str | None
    scope: str | None
    scope_complete: bool


def _observe(name: str, result: Any) -> ToolObservation:
    sc = result.structured_content if isinstance(result.structured_content, dict) else {}
    return ToolObservation(
        tool=name,
        outcome=sc.get("outcome") if not result.is_error else "ERROR",
        scope=sc.get("scope"),
        scope_complete=bool(sc.get("scope_complete")) and not result.is_error,
    )


def _render(result: Any) -> str:
    """Tool output for the model: the structured ToolResult as JSON, else the text content."""
    if result.structured_content is not None:
        return json.dumps(result.structured_content, ensure_ascii=False)
    return "\n".join(getattr(c, "text", "") for c in result.content)


def _wrap(
    client: Client,
    name: str,
    description: str,
    schema: dict[str, Any],
    log: list[ToolObservation],
) -> BaseTool:
    async def call(**kwargs: Any) -> str:
        result = await client.call_tool(name, kwargs, raise_on_error=False, timeout=TOOL_TIMEOUT_S)
        log.append(_observe(name, result))
        text = _render(result)
        # Denials and argument errors reach the model as a failed call, never as evidence.
        return f"TOOL CALL FAILED: {text}" if result.is_error else text

    return StructuredTool(
        name=name,
        description=description,
        args_schema=schema,
        coroutine=call,
    )


@asynccontextmanager
async def mcp_tools(
    url: str, token: str, log: list[ToolObservation]
) -> AsyncIterator[list[BaseTool]]:
    """LangChain tools for every tool the server grants `token`, valid inside the block.
    Every call's outcome and scope is appended to `log`."""
    async with Client(url, auth=token) as client:
        listed = await client.list_tools()
        yield [_wrap(client, t.name, t.description or "", t.input_schema, log) for t in listed]


# =============================================================================== agent middleware

NUDGE_NAME = "roboguard_nudge"
NUDGE = (
    "Your previous message was not a tool call, so it was discarded. Do not write analysis "
    "as text. If you still need evidence, call a tool. Otherwise call {tool} now with your "
    "complete response."
)


class RequireStructuredResponse(AgentMiddleware):
    def __init__(self, response_tool: str, max_nudges: int = 2) -> None:
        super().__init__()
        self.response_tool = response_tool
        self.max_nudges = max_nudges

    @hook_config(can_jump_to=["model"])
    def after_model(self, state: dict[str, Any], runtime: Any) -> dict[str, Any] | None:
        messages = state["messages"]
        last = messages[-1] if messages else None
        if not isinstance(last, AIMessage) or last.tool_calls or state.get("structured_response"):
            return None
        nudges = sum(isinstance(m, HumanMessage) and m.name == NUDGE_NAME for m in messages)
        if nudges >= self.max_nudges:
            return None
        return {
            "messages": [
                RemoveMessage(id=last.id),
                HumanMessage(NUDGE.format(tool=self.response_tool), name=NUDGE_NAME),
            ],
            "jump_to": "model",
        }


class KeepLatestFailedResponse(AgentMiddleware):
    def __init__(self, response_tool: str) -> None:
        super().__init__()
        self.response_tool = response_tool

    def before_model(self, state: dict[str, Any], runtime: Any) -> dict[str, Any] | None:
        messages = state["messages"]
        attempts = [
            m
            for m in messages
            if isinstance(m, AIMessage)
            and m.tool_calls
            and all(c["name"] == self.response_tool for c in m.tool_calls)
        ]
        if len(attempts) < 2:
            return None
        stale = attempts[:-1]
        call_ids = {c["id"] for m in stale for c in m.tool_calls}
        errors = [m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id in call_ids]
        return {"messages": [RemoveMessage(id=m.id) for m in [*stale, *errors]]}


# ========================================================================================= runner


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
