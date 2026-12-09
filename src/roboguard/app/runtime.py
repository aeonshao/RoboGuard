"""Process-wide application runtime for the reviewer UI.

Architecture placement: composition root. Builds, once per process, everything a review
needs: evidence store, the in-process MCP servers (localhost only, random port, fresh
token secret), database, pinned policy pack, capability registry, chat model, embeddings
model for precedent search, and review service. The UI holds one Runtime and never
constructs these itself.
"""

from __future__ import annotations

import contextlib
import secrets
import threading
from dataclasses import dataclass, field

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel

from roboguard import config
from roboguard.capabilities import CapabilityRegistry
from roboguard.evidence.store import EvidenceStore
from roboguard.llm import chat_model, embedding_model
from roboguard.mcp.app import serve_in_thread
from roboguard.mcp.credentials import TokenIssuer
from roboguard.policy import PolicyPack, PolicyRegistry
from roboguard.service import ReviewService
from roboguard.storage.db import init_db, make_engine
from roboguard.storage.repository import ReviewRepository
from roboguard.workflow.manager import ReviewDeps


@dataclass
class Runtime:
    service: ReviewService
    pack: PolicyPack
    store: EvidenceStore
    model_name: str
    # One review at a time per process: protects the provider rate limit and daily quota.
    review_lock: threading.Lock = field(default_factory=threading.Lock)
    _stack: contextlib.ExitStack = field(default_factory=contextlib.ExitStack, repr=False)

    def close(self) -> None:
        self._stack.close()


class ConfigurationError(RuntimeError):
    """A required deployment setting is missing."""


def build_runtime(
    model: BaseChatModel | None = None,
    model_name: str = config.LLM_MODEL,
    database_url: str = config.DATABASE_URL,
    embedder: Embeddings | None = None,
) -> Runtime:
    if config.ENV == "deploy" and database_url.startswith("sqlite"):
        # A local file is erased whenever a hosted container restarts: refuse to lose history.
        raise ConfigurationError("ROBOGUARD_DATABASE_URL must be set when ROBOGUARD_ENV=deploy")
    pack = PolicyRegistry().load(
        config.POLICY_ID, config.POLICY_VERSION, allow_draft=config.ALLOW_DRAFT_POLICY
    )
    registry = CapabilityRegistry()
    registry.validate(pack)  # fail at startup, not mid-review
    store = EvidenceStore()
    engine = make_engine(database_url)
    init_db(engine)
    repo = ReviewRepository(engine)

    stack = contextlib.ExitStack()
    secret = secrets.token_urlsafe(48)  # never leaves this process
    mcp_url = stack.enter_context(serve_in_thread(store, secret))
    deps = ReviewDeps(
        pack=pack,
        registry=registry,
        store=store,
        model=model or chat_model(),
        issuer=TokenIssuer(secret),
        mcp_url=mcp_url,
        precedents=repo,  # past decisions live in the same database as reviews
        embedder=embedder or embedding_model(),
    )
    service = ReviewService(deps, repo, model_name)
    return Runtime(service=service, pack=pack, store=store, model_name=model_name, _stack=stack)
