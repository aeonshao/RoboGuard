"""Chat model factory. The only place a provider is chosen.

Shared by every LLM component (specialists, Supervisor, Adjudicator) and by precedent
search, which needs an embeddings model. The provider is a ROBOGUARD_LLM setting, not code.
One chat model instance is shared per process so its rate limiter covers every call.
"""

from __future__ import annotations

import json

from json_repair import repair_json
from langchain.chat_models import init_chat_model
from langchain.embeddings import init_embeddings
from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.rate_limiters import InMemoryRateLimiter
from pydantic import BaseModel, ValidationError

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
    return init_chat_model(
        name,
        model_provider=provider,
        temperature=0,
        rate_limiter=rate_limiter(requests_per_minute),
    )


def embedding_model(spec: str = config.EMBEDDING_MODEL) -> Embeddings:
    """Embeddings model for `spec` ("<provider>:<model>"), used to search past decisions."""
    provider, sep, name = spec.partition(":")
    if not sep or not name:
        raise ValueError(f"embeddings spec must be '<provider>:<model>', got {spec!r}")
    return init_embeddings(name, provider=provider)


async def structured_call[T: BaseModel](
    model: BaseChatModel, schema: type[T], messages: list[BaseMessage]
) -> tuple[T | None, str | None, bool]:
    """Ask for a `schema` object; returns (result, error, repaired).

    If the model's output does not parse, its JSON is repaired (truncation, trailing commas,
    unquoted keys); if that still fails, the model gets one retry with the parse error.
    `repaired` records that either step was needed. Provider misconfiguration raises.
    """
    errors: list[str] = []
    for attempt in range(2):
        try:
            out = await model.with_structured_output(schema, include_raw=True).ainvoke(messages)
        except Exception as e:
            raise_if_configuration_error(e)
            return None, f"{type(e).__name__}: {e}", attempt > 0
        if isinstance(out.get("parsed"), schema):
            return out["parsed"], None, attempt > 0
        raw = out.get("raw")
        text = _raw_text(raw)
        try:
            return schema.model_validate(repair_json(text, return_objects=True)), None, True
        except (ValidationError, ValueError, TypeError) as e:
            errors.append(f"{type(e).__name__}: {str(e)[:300]}")
        messages = [
            *messages,
            *([raw] if isinstance(raw, AIMessage) else []),
            HumanMessage(
                "Your previous reply could not be read as the required JSON object "
                f"({errors[-1]}). Reply again with only that JSON object."
            ),
        ]
    return None, "; ".join(errors), True


def _raw_text(raw: object) -> str:
    """The JSON text a model produced, from a tool call's arguments or its message text."""
    if isinstance(raw, AIMessage):
        if raw.tool_calls:
            return json.dumps(raw.tool_calls[0]["args"])
        if raw.invalid_tool_calls:
            return str(raw.invalid_tool_calls[0].get("args") or "")
        return raw.text if isinstance(raw.text, str) else str(raw.content)
    return str(raw or "")
