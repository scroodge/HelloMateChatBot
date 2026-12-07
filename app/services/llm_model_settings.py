"""Runtime-selected chat model (owner override from the Mini App).

``LLM_MODEL`` in the environment stays the default. The owner can pick another model tag in the
Mini App; the choice lives in one global bot setting and is read through a tiny TTL cache, so the
bot process and the API process both pick it up within seconds without a restart and without
rebuilding the provider graph.

Only the chat model is selectable here. ``LLM_EMBEDDING_MODEL`` is not: changing it would leave
the stored recall/RAG vectors incompatible.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from time import monotonic
from typing import Protocol

logger = logging.getLogger(__name__)

LLM_MODEL_SETTING = "llm_model"
MAX_MODEL_LENGTH = 128
CACHE_TTL_SECONDS = 5.0


class BotSettingsStore(Protocol):
    """The two global-setting calls this service needs (``SettingsService`` satisfies it)."""

    def get_bot_setting(self, key: str, default: str = "") -> str: ...

    def set_bot_setting(self, key: str, value: str) -> str: ...


def sanitize_model_name(raw: str | None) -> str:
    """Return a usable model tag, or ``""`` when the value means "no override"."""

    value = (raw or "").strip()
    if not value or len(value) > MAX_MODEL_LENGTH or any(char.isspace() for char in value):
        return ""
    return value


class LlmModelSettings:
    """Resolve the effective chat model: Mini App override, otherwise the ``.env`` default."""

    def __init__(
        self,
        settings_service: BotSettingsStore,
        default_model: str,
        *,
        ttl_seconds: float = CACHE_TTL_SECONDS,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._settings = settings_service
        self.default_model = default_model
        self._ttl = ttl_seconds
        self._clock = clock
        self._cached_override: str | None = None
        self._cached_at = float("-inf")

    def override(self) -> str:
        """Return the stored override, or ``""`` when the owner uses the ``.env`` default."""

        now = self._clock()
        if self._cached_override is not None and now - self._cached_at < self._ttl:
            return self._cached_override
        try:
            value = sanitize_model_name(self._settings.get_bot_setting(LLM_MODEL_SETTING, ""))
        except Exception:  # a broken read must never break reply generation
            logger.warning(
                "Could not read the %s setting; using the default chat model.",
                LLM_MODEL_SETTING,
                exc_info=True,
            )
            return self._cached_override or ""
        self._cached_override = value
        self._cached_at = now
        return value

    def current(self) -> str:
        """Return the model a generation should use. Never raises."""

        return self.override() or self.default_model

    def set(self, model: str) -> str:
        """Persist the override (``""`` clears it) and return the effective model."""

        value = sanitize_model_name(model)
        self._settings.set_bot_setting(LLM_MODEL_SETTING, value)
        self._cached_override = value
        self._cached_at = self._clock()
        return self.current()
