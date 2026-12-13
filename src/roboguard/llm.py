"""Chat model factory. The only place a provider is chosen.

Architecture placement: shared by every LLM component (specialists, Supervisor,
Adjudicator) and by precedent search, which needs an embeddings model. Switching Ollama <->
Gemini is a ROBOGUARD_LLM change, not a code change; the embeddings model follows it.
"""

from __future__ import annotations

from langchain.chat_models import init_chat_model
from langchain.embeddings import init_embeddings
from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.rate_limiters import InMemoryRateLimiter

from roboguard import config

# Provider errors that no retry can fix: the deployment is misconfigured. Matched on the
# error text so the check stays provider-agnostic.
_CONFIGURATION_MARKERS = (
    "api key not valid",
    "api_key_invalid",
    "invalid api key",
    "incorrect api key",
    "unauthenticated",
    "permission_denied",
    "permission denied",
    "authenticationerror",
)


class ModelConfigurationError(RuntimeError):
    """The model provider rejected the deployment's credentials or permissions."""


def raise_if_configuration_error(error: Exception) -> None:
    """Re-raise `error` as ModelConfigurationError if retrying cannot help.

    Agent components call this before turning a model failure into a recoverable task
    error, so a bad key fails the whole review at once instead of every task in turn.
    """
    text = f"{type(error).__name__} {error}".lower()
    if any(marker in text for marker in _CONFIGURATION_MARKERS):
        raise ModelConfigurationError(
            f"model provider rejected the configuration: {error}"
        ) from error


def rate_limiter(requests_per_minute: float) -> InMemoryRateLimiter | None:
    """Token bucket that spaces requests evenly; bursts are not allowed (bucket size 1)."""
    if requests_per_minute <= 0:
        return None
    return InMemoryRateLimiter(
        requests_per_second=requests_per_minute / 60, check_every_n_seconds=0.1, max_bucket_size=1
    )


def chat_model(
    spec: str = config.LLM_MODEL, requests_per_minute: float = config.LLM_REQUESTS_PER_MINUTE
) -> BaseChatModel:
    """Deterministic-as-possible chat model for `spec` ("<provider>:<model>"). Create one per
    process and share it: the rate limit applies per model instance."""
    provider, sep, name = spec.partition(":")
    if not sep or not name:
        raise ValueError(f"model spec must be '<provider>:<model>', got {spec!r}")
    kwargs: dict = {"temperature": 0, "rate_limiter": rate_limiter(requests_per_minute)}
    if provider == "ollama":
        kwargs["num_ctx"] = config.OLLAMA_NUM_CTX
        kwargs["num_predict"] = config.OLLAMA_NUM_PREDICT
        if config.OLLAMA_REASONING is not None:
            kwargs["reasoning"] = config.OLLAMA_REASONING
    return init_chat_model(name, model_provider=provider, **kwargs)


def embedding_model(spec: str = config.EMBEDDING_MODEL) -> Embeddings:
    """Embeddings model for `spec` ("<provider>:<model>"), used to search past decisions."""
    provider, sep, name = spec.partition(":")
    if not sep or not name:
        raise ValueError(f"embeddings spec must be '<provider>:<model>', got {spec!r}")
    return init_embeddings(name, provider=provider)
