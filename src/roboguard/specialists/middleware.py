"""Agent middleware keeping specialist runs on track within a small context window.

Architecture placement: "Evidence specialists" robustness. Neither class fabricates or
alters a response; both only remove messages that no longer help the model.

RequireStructuredResponse: small models often end a run by writing analysis as plain text
    instead of calling the response tool. The narrative is deleted and the model sent back
    with an explicit correction, at most `max_nudges` times.
KeepLatestFailedResponse: every rejected structured-response attempt repeats the whole
    response, so a few schema corrections can exhaust the context. Before each model call,
    all but the latest attempt (and its error) are deleted.
"""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage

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
