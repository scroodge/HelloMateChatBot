"""LLM provider factory.

Two pillars use the model (docs/adr/0003): ``contacts`` (the global ``LLM_*`` group, unchanged
behaviour, contact stop sequences) and ``assistant`` (the ``ASSISTANT_LLM_*`` group resolved by
``Config``, no contact stop sequences, may use Anthropic).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from app.config import Config
from app.services.llm.anthropic_provider import AnthropicProvider
from app.services.llm.ollama_provider import OllamaProvider
from app.services.llm.openai_provider import OpenAIProvider

Pillar = Literal["contacts", "assistant"]
Provider = OllamaProvider | OpenAIProvider | AnthropicProvider


def _build_provider(
    config: Config,
    provider_name: str,
    base_url: str,
    model: str,
    api_key: str,
    *,
    max_tokens: int,
    stop_sequences: tuple[str, ...] | None,
    model_resolver: Callable[[], str] | None = None,
) -> Provider:
    """Create one provider with the application's resilience settings."""

    resilience = {
        "timeout_seconds": config.llm_timeout_seconds,
        "max_concurrency": config.llm_max_concurrency,
        "max_retries": config.llm_max_retries,
    }
    if provider_name == "anthropic":
        return AnthropicProvider(
            base_url=base_url or "https://api.anthropic.com",
            model=model,
            api_key=api_key,
            max_tokens=max_tokens,
            **resilience,
        )
    if provider_name == "openai":
        return OpenAIProvider(
            base_url=base_url or "https://api.openai.com",
            model=model,
            api_key=api_key,
            max_tokens=max_tokens,
            temperature=config.llm_temperature,
            stop_sequences=stop_sequences,
            **resilience,
        )
    return OllamaProvider(
        base_url=base_url,
        model=model,
        max_tokens=max_tokens,
        temperature=config.llm_temperature,
        stop_sequences=stop_sequences,
        model_resolver=model_resolver,
        think=config.llm_think,
        **resilience,
    )


def build_llm_provider(
    config: Config,
    pillar: Pillar = "contacts",
    *,
    model_resolver: Callable[[], str] | None = None,
) -> Provider:
    """Create the configured primary LLM provider for a pillar.

    ``model_resolver`` is the Mini App model override (``LlmModelSettings.current``). It applies
    to Ollama providers: the owner can switch model tags without a restart.
    """

    if pillar == "assistant":
        return _build_provider(
            config,
            config.assistant_llm_provider,
            config.assistant_llm_base_url,
            config.assistant_llm_model,
            config.assistant_llm_api_key,
            max_tokens=config.assistant_llm_max_tokens,
            stop_sequences=(),  # the contact stop sequences would truncate assistant answers
            model_resolver=model_resolver,
        )
    return _build_provider(
        config,
        config.llm_provider,
        config.llm_base_url,
        config.llm_model,
        config.llm_api_key,
        max_tokens=config.llm_max_tokens,
        stop_sequences=None,
        model_resolver=model_resolver,
    )


def build_fallback_llm_provider(config: Config, pillar: Pillar = "contacts") -> Provider | None:
    """Create an explicitly enabled fallback, otherwise preserve primary-only routing.

    The assistant never inherits the global fallback: it may be a cloud provider that was
    chosen for contacts. It has a fallback only through ``ASSISTANT_LLM_FALLBACK_*``.
    """

    if pillar == "assistant":
        if not config.assistant_llm_fallback_provider:
            return None
        return _build_provider(
            config,
            config.assistant_llm_fallback_provider,
            config.assistant_llm_fallback_base_url,
            config.assistant_llm_fallback_model,
            config.assistant_llm_fallback_api_key,
            max_tokens=config.assistant_llm_max_tokens,
            stop_sequences=(),
        )
    if not config.llm_fallback_provider:
        return None
    return _build_provider(
        config,
        config.llm_fallback_provider,
        config.llm_fallback_base_url,
        config.llm_fallback_model,
        config.llm_fallback_api_key,
        max_tokens=config.llm_max_tokens,
        stop_sequences=None,
    )
