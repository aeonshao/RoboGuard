"""Action agent (LLM): carries out a decided case's action through the RecordAction write tool.

It runs after the Policy Engine has decided. It sees only the decision's structured fields
and the policy's own rule titles and action labels, never case content, findings or any
free text from the review, so text planted in a submission cannot reach the one agent that
can write. Its single tool, RecordAction, records the action and a short notice to the
submitter. Only the action the Policy Engine chose is accepted, and the Action Service
decides from the decision itself whether the action applies now or waits for a reviewer.

The write tool is on neither MCP server and in no specialist role's permissions; tests
check that no agent that reads case content imports this module.
"""

from __future__ import annotations

import asyncio

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError

from roboguard.contracts import (
    RECORD_COMPLIANT,
    REFER_MANUAL_ASSESSMENT,
    DecisionProposal,
    RuleStatus,
)
from roboguard.policy import PolicyPack

AGENT = "action_agent"
MAX_NOTICE_CHARS = 600
MAX_TRIES = 2
CALL_TIMEOUT_S = 30  # the review stays RUNNING, and locked, until this returns
APPROVAL_SENTENCE = "A reviewer must approve this action before it takes effect."

# Actions that come from the Policy Engine rather than from a tier row of the policy.
_ENGINE_ACTIONS = {
    RECORD_COMPLIANT: "Record the submission as compliant",
    REFER_MANUAL_ASSESSMENT: "Refer the case for manual assessment",
}


class RecordAction(BaseModel):
    """Record the case action and the notice sent to the submitter."""

    action_id: str = Field(description="The action ID given in the decision, copied exactly.")
    notice: str = Field(
        max_length=MAX_NOTICE_CHARS,
        description="Two or three plain sentences to the submitter: the action, the rules "
        "involved, and whether a reviewer must approve it first.",
    )


WRITE_TOOL = RecordAction.__name__

SYSTEM = f"""\
# Role: Action Agent

You carry out the decision on one deployment submission in RoboGuard. The Policy Engine has
already decided; you do not change the decision. Call the {WRITE_TOOL} tool exactly once,
with the decision's action ID copied exactly and a short notice to the submitter. The
notice states the action, names the rules involved, and says whether a reviewer must
approve the action before it takes effect. Plain text, no markdown, at most 400
characters. Do not invent findings, evidence or rules.
"""


def action_label(pack: PolicyPack, action_id: str) -> str:
    """The policy's human label for an action ID."""
    for tier in pack.tiers.values():
        if tier.action_id == action_id:
            return tier.action_label or action_id
    return _ENGINE_ACTIONS.get(action_id, action_id)


def _rule_ids(decision: DecisionProposal, status: RuleStatus) -> list[str]:
    return sorted(o.rule_id for o in decision.rule_outcomes.values() if o.status is status)


def action_brief(pack: PolicyPack, decision: DecisionProposal) -> str:
    """The agent's whole view of the case: structured decision fields and policy text only."""
    failed = _rule_ids(decision, RuleStatus.FAIL)
    unresolved = ", ".join(_rule_ids(decision, RuleStatus.UNKNOWN)) or "none"
    approval = "yes" if decision.requires_human_review else "no"
    return "\n".join(
        [
            f"Assessment: {decision.assessment.value}",
            f"Highest tier: {decision.highest_tier or 'none'}",
            f"Action ID: {decision.primary_action}",
            f"Action: {action_label(pack, decision.primary_action)}",
            f"Requires reviewer approval: {approval}",
            "Rules failed:",
            *(f"- {r} ({pack.rules[r].tier_id}): {pack.rules[r].title}" for r in failed),
            *([] if failed else ["- none"]),
            f"Rules left unresolved: {unresolved}",
        ]
    )


def fallback_notice(pack: PolicyPack, decision: DecisionProposal) -> str:
    """The notice used when the agent gives no valid answer: the same facts, fixed wording."""
    failed = _rule_ids(decision, RuleStatus.FAIL)
    rules = f" Rules involved: {', '.join(failed)}." if failed else ""
    wait = f" {APPROVAL_SENTENCE}" if decision.requires_human_review else ""
    return (
        f"{action_label(pack, decision.primary_action)} ({decision.primary_action}).{rules}{wait}"
    )


def _read_call(reply: object, decision: DecisionProposal) -> tuple[RecordAction | None, str]:
    calls = [c for c in getattr(reply, "tool_calls", None) or [] if c["name"] == WRITE_TOOL]
    if not calls:
        return None, f"no {WRITE_TOOL} call in the reply"
    try:
        call = RecordAction.model_validate(calls[0]["args"])
    except ValidationError as e:
        return None, f"invalid {WRITE_TOOL} arguments: {str(e)[:300]}"
    if call.action_id != decision.primary_action:
        return (
            None,
            f"action {call.action_id!r} is not the decided action {decision.primary_action!r}",
        )
    if not call.notice.strip():
        return None, "the notice is empty"
    return call, ""


async def propose_action(
    model: BaseChatModel, pack: PolicyPack, decision: DecisionProposal
) -> tuple[RecordAction | None, str | None]:
    """Ask the agent for its RecordAction call; returns (call, None) or (None, error).

    A call naming any action other than the decided one is refused and the agent is told
    why, once. Every model error, including provider misconfiguration and timeouts, is
    returned rather than raised: the notice is optional and the caller falls back safely, so
    a finished review is never lost over it.
    """
    messages: list[BaseMessage] = [
        SystemMessage(SYSTEM),
        HumanMessage(action_brief(pack, decision)),
    ]
    error = ""
    for _ in range(MAX_TRIES):
        try:
            bound = model.bind_tools([RecordAction], tool_choice=WRITE_TOOL)
            reply = await asyncio.wait_for(bound.ainvoke(messages), CALL_TIMEOUT_S)
        except Exception as e:  # any failure: the caller uses the fixed notice
            return None, f"{type(e).__name__}: {e}"[:300]
        call, error = _read_call(reply, decision)
        if call is not None:
            return call, None
        # The refused tool call is not replayed: a tool call with no matching tool result
        # is rejected by most providers, so the correction goes in as a plain message.
        messages = [
            *messages,
            HumanMessage(
                f"Your previous {WRITE_TOOL} call was not accepted: {error}. Call "
                f"{WRITE_TOOL} once with action ID {decision.primary_action}."
            ),
        ]
    return None, error
