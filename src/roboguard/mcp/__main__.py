"""Serve RoboGuard MCP and External MCP: python -m roboguard.mcp"""

import uvicorn

from roboguard import config
from roboguard.evidence.store import EvidenceStore
from roboguard.mcp.app import build_app

if __name__ == "__main__":
    app = build_app(EvidenceStore(), config.mcp_secret())
    uvicorn.run(app, host=config.MCP_HOST, port=config.MCP_PORT)
