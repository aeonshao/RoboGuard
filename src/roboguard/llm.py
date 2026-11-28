"""Chat model factory. The only place a provider is chosen.

Architecture placement: shared by every LLM component (specialists, Supervisor,
Adjudicator). Switching Ollama <-> Gemini is a ROBOGUARD_LLM change, not a code change.
"""

from __future__ import annotations

from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel

from roboguard import config


def chat_model(spec: str = config.LLM_MODEL) -> BaseChatModel:
    """Deterministic-as-possible chat model for `spec` ("<provider>:<model>")."""
    provider, sep, name = spec.partition(":")
    if not sep or not name:
        raise ValueError(f"model spec must be '<provider>:<model>', got {spec!r}")
    kwargs: dict = {"temperature": 0}
    if provider == "ollama":
        kwargs["num_ctx"] = config.OLLAMA_NUM_CTX
        kwargs["num_predict"] = config.OLLAMA_NUM_PREDICT
        if config.OLLAMA_REASONING is not None:
            kwargs["reasoning"] = config.OLLAMA_REASONING
    return init_chat_model(name, model_provider=provider, **kwargs)
