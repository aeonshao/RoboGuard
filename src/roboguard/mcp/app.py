"""ASGI app serving both MCP servers in one process.

Architecture placement: deployment wiring for "MCP tools and permissions". Endpoints:
    /internal/mcp   RoboGuard MCP   (audience roboguard-internal)
    /external/mcp   External MCP    (audience roboguard-external)
Separate audiences keep the credentials disjoint even though the servers share a process.

Run with:  python -m roboguard.mcp      (requires ROBOGUARD_MCP_SECRET)
"""

from __future__ import annotations

from fastmcp.utilities.lifespan import combine_lifespans
from starlette.applications import Starlette
from starlette.routing import Mount

from roboguard.evidence.store import EvidenceStore
from roboguard.mcp.external import build_external_server
from roboguard.mcp.internal import build_internal_server

INTERNAL_PATH = "/internal"
EXTERNAL_PATH = "/external"
MCP_PATH = "/mcp"


def build_app(store: EvidenceStore, secret: str) -> Starlette:
    internal = build_internal_server(store, secret).http_app(path=MCP_PATH)
    external = build_external_server(store, secret).http_app(path=MCP_PATH)
    return Starlette(
        routes=[Mount(INTERNAL_PATH, app=internal), Mount(EXTERNAL_PATH, app=external)],
        lifespan=combine_lifespans(internal.lifespan, external.lifespan),
    )


def endpoint(base_url: str, external: bool = False) -> str:
    """Client URL for a server, e.g. endpoint('http://127.0.0.1:8765')."""
    return base_url.rstrip("/") + (EXTERNAL_PATH if external else INTERNAL_PATH) + MCP_PATH
