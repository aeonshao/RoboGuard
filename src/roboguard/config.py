"""Runtime configuration. The only module that reads environment variables.

Architecture placement: cross-cutting. Importing this module loads `.env` from the repo
root without overriding variables already set in the process, then applies the tracing
policy. Every value can be overridden by environment variable for deployment.

Directory conventions (both are immutable, versioned releases):
    policies/<policy_id>/<version>/policy.md
    data/<dataset_version>/...       one self-contained dataset release

Runtime vs. evaluation-only dataset files are separated in code: runtime loaders live in
roboguard.evidence, evaluation loaders in roboguard.evaluation.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env", override=False)

# "dev" or "deploy". Deploy disables LangSmith tracing unless explicitly allowed.
ENV = os.environ.get("ROBOGUARD_ENV", "dev")
if ENV == "deploy" and os.environ.get("ROBOGUARD_ALLOW_TRACING") != "true":
    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING_V2"] = "false"

# ========================================================================================= policy

POLICY_ID = os.environ.get("ROBOGUARD_POLICY_ID", "indoor-amr-deployment-readiness")
POLICY_VERSION = os.environ.get("ROBOGUARD_POLICY_VERSION", "1.1.0")
# Draft packs load in dev; a deployment must opt in explicitly (fail closed otherwise).
ALLOW_DRAFT_POLICY = (
    os.environ.get("ROBOGUARD_ALLOW_DRAFT_POLICY", "true" if ENV == "dev" else "false").lower()
    == "true"
)

# =========================================================================================== data

POLICY_DIR = Path(os.environ.get("ROBOGUARD_POLICY_DIR", REPO_ROOT / "policies"))
DATA_DIR = Path(os.environ.get("ROBOGUARD_DATA_DIR", REPO_ROOT / "data"))
DATASET_VERSION = os.environ.get("ROBOGUARD_DATASET_VERSION", "1.1.0")


def dataset_dir(version: str = DATASET_VERSION) -> Path:
    return DATA_DIR / version


# ============================================================================================ MCP

MCP_HOST = os.environ.get("ROBOGUARD_MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("ROBOGUARD_MCP_PORT", "8765"))
MCP_BASE_URL = os.environ.get("ROBOGUARD_MCP_URL", f"http://{MCP_HOST}:{MCP_PORT}")


def mcp_secret() -> str:
    """Shared HS256 key for MCP tokens. Must be set in the environment; never committed."""
    secret = os.environ.get("ROBOGUARD_MCP_SECRET")
    if not secret:
        raise RuntimeError("ROBOGUARD_MCP_SECRET is not set")
    return secret


# ========================================================================================= access

# When set, running reviews and uploading submissions require this code (history stays
# open). Protects a public deployment's model quota. Secret: set it on the platform only.
ACCESS_CODE = os.environ.get("ROBOGUARD_ACCESS_CODE") or None

# ======================================================================================== storage

# SQLAlchemy URL. Plain postgres:// URLs (e.g. Supabase) are accepted. Deployments must
# set this: the default SQLite file is lost wherever the filesystem is ephemeral.
DATABASE_URL = os.environ.get(
    "ROBOGUARD_DATABASE_URL", f"sqlite:///{REPO_ROOT / 'var' / 'roboguard.db'}"
)
# Fixed review reference date (YYYY-MM-DD) for replaying a frozen dataset; unset = the
# date each review starts.
REFERENCE_DATE = os.environ.get("ROBOGUARD_REFERENCE_DATE") or None

# ======================================================================================= workflow

# Planning rounds after Intake (initial investigation + follow-ups).
MAX_ROUNDS = int(os.environ.get("ROBOGUARD_MAX_ROUNDS", "3"))
# Dispatches per (rule, subject) pair or open rule before it is left unresolved.
MAX_ATTEMPTS = int(os.environ.get("ROBOGUARD_MAX_ATTEMPTS", "3"))

# ============================================================================== external search

# "auto": live search (Tavily) for uploaded submissions when TAVILY_API_KEY is set, frozen
# replay for dataset cases. "replay": replay for everything.
EXTERNAL_SEARCH = os.environ.get("ROBOGUARD_EXTERNAL_SEARCH", "auto")
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY") or None

# ============================================================================================ LLM

# "<provider>:<model>" as accepted by LangChain's init_chat_model.
LLM_MODEL = os.environ.get("ROBOGUARD_LLM", "google_genai:gemini-3.5-flash-lite")
# Client-side request cap shared by every model call in the process; 0 = unlimited.
# Gemini's free tier allows 15 requests/minute.
LLM_REQUESTS_PER_MINUTE = float(os.environ.get("ROBOGUARD_LLM_RPM", "14"))
# Specialist tasks run concurrently within a round, up to this many at once.
MAX_CONCURRENCY = int(os.environ.get("ROBOGUARD_MAX_CONCURRENCY", "2"))

# ============================================================================ precedents

# Embeddings model for precedent search, "<provider>:<model>" as accepted by LangChain's
# init_embeddings. Uses the same Gemini key as the chat model.
EMBEDDING_MODEL = os.environ.get("ROBOGUARD_EMBEDDING_MODEL", "google_genai:gemini-embedding-001")
# How many past decisions to retrieve per case, and the lowest cosine similarity that
# counts as "similar facts". Descriptions share one template, so unrelated cases still
# score fairly high; check the cutoff against real scores when the embedding model changes.
PRECEDENT_TOP_K = 3
PRECEDENT_MIN_SIMILARITY = 0.85
