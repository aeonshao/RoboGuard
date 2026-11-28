"""ASGI app serving both MCP servers in one process.

Architecture placement: deployment wiring for "MCP tools and permissions". Endpoints:
    /internal/mcp   RoboGuard MCP   (audience roboguard-internal)
    /external/mcp   External MCP    (audience roboguard-external)
Separate audiences keep the credentials disjoint even though the servers share a process.

Run with:  python -m roboguard.mcp      (requires ROBOGUARD_MCP_SECRET)
"""

from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager

import uvicorn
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


@contextmanager
def serve_in_thread(store: EvidenceStore, secret: str, startup_timeout: float = 10.0):
    """Serve both MCP servers on a free localhost port for the duration of the block.

    For tests and single-process dev tools; deployments run `python -m roboguard.mcp`.
    Yields the base URL.
    """
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(build_app(store, secret), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + startup_timeout
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("MCP server did not start")
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
