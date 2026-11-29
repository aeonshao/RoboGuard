"""Bridge from an authenticated MCP session to LangChain tools.

Architecture placement: the specialist side of "MCP tools and permissions". Lists the
tools the server grants this token (the server filters by role) and wraps each as a
LangChain StructuredTool using the server's own description and input schema, so the
model sees exactly the agent-facing contract defined in roboguard.mcp.

Replaces langchain-mcp-adapters, which does not yet support MCP SDK 2 (used by FastMCP 4).
One session is held open for the whole agent run.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastmcp import Client
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict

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
