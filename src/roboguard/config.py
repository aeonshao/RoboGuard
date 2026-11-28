"""Deployment configuration: where policy packs and datasets live.

Architecture placement: cross-cutting. Every path can be overridden by environment
variable so a hosted deployment can point at mounted storage instead of the repo.

Directory conventions (both are immutable, versioned releases):
    policies/<policy_id>/<version>/policy.md
    data/<dataset_version>/...       one self-contained dataset release

Runtime vs. evaluation-only files inside a dataset release are separated in code:
runtime loaders live in roboguard.evidence, evaluation loaders in
roboguard.evaluation. Agents must only ever reach the former.
"""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

POLICY_DIR = Path(os.environ.get("ROBOGUARD_POLICY_DIR", REPO_ROOT / "policies"))
DATA_DIR = Path(os.environ.get("ROBOGUARD_DATA_DIR", REPO_ROOT / "data"))
DATASET_VERSION = os.environ.get("ROBOGUARD_DATASET_VERSION", "1.1.0")


def dataset_dir(version: str = DATASET_VERSION) -> Path:
    return DATA_DIR / version


MCP_HOST = os.environ.get("ROBOGUARD_MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("ROBOGUARD_MCP_PORT", "8765"))
MCP_BASE_URL = os.environ.get("ROBOGUARD_MCP_URL", f"http://{MCP_HOST}:{MCP_PORT}")


def mcp_secret() -> str:
    """Shared HS256 key for MCP tokens. Must be set in the environment; never committed."""
    secret = os.environ.get("ROBOGUARD_MCP_SECRET")
    if not secret:
        raise RuntimeError("ROBOGUARD_MCP_SECRET is not set")
    return secret
