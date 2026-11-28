"""Agent middleware enforcing that a specialist ends with its structured response.

Architecture placement: "Evidence specialists" robustness. Small local models often end a
run by writing analysis as plain text instead of calling the response tool, which would
otherwise leave the task without findings. When that happens this middleware deletes the
narrative message (freeing context) and sends the model back with an explicit correction,
at most `max_nudges` times. It never fabricates a response.
"""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage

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
