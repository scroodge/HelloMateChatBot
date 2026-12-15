"""Application configuration loaded from environment variables."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

GLOBAL_LLM_PROVIDERS = {"ollama", "openai"}
ASSISTANT_LLM_PROVIDERS = {"ollama", "openai", "anthropic"}
DEFAULT_LLM_MODEL = "qwen3.5:9b-offtech-v1"
DEFAULT_LLM_BASE_URLS = {
    "openai": "https://api.openai.com",
    "anthropic": "https://api.anthropic.com",
}


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def _parse_admin_user_ids(raw_value: str) -> set[int]:
    admin_ids: set[int] = set()
    for part in raw_value.split(","):
        value = part.strip()
        if not value:
            continue
        admin_ids.add(int(value))
    return admin_ids


def _parse_bool(raw_value: str, default: bool = False) -> bool:
    if not raw_value:
        return default
    return raw_value.strip().lower() in {"1", "true", "yes", "on"}


def _resolve_connection(
    prefix: str, provider: str, base_url: str, model: str, api_key: str
) -> tuple[str, str, str, str]:
    """Validate one explicit assistant connection group and fill provider-specific defaults."""

    if provider not in ASSISTANT_LLM_PROVIDERS:
        raise ConfigError(f"{prefix}_PROVIDER must be ollama, openai or anthropic.")
    if not model:
        raise ConfigError(f"{prefix}_MODEL is required when {prefix}_* is configured.")
    base_url = base_url or DEFAULT_LLM_BASE_URLS.get(provider, "")
    if not base_url:
        raise ConfigError(f"{prefix}_BASE_URL is required for the ollama provider.")
    if provider in {"openai", "anthropic"} and not api_key:
        raise ConfigError(f"{prefix}_API_KEY is required for the {provider} provider.")
    return provider, base_url, model, api_key


def resolve_assistant_llm(
    env: os._Environ[str] | dict[str, str],
    global_group: tuple[str, str, str, str],
    global_max_tokens: int,
) -> dict[str, object]:
    """Resolve the assistant's LLM settings (docs/adr/0003).

    Inheritance is group-wise: if none of provider, base URL, model and key is set, the
    assistant uses the global group unchanged; if any is set, the group is explicit and must be
    complete, so an ``anthropic`` provider can never inherit an Ollama URL or model. The global
    fallback is never inherited (it may be a cloud provider chosen for contacts); the assistant
    has a fallback only through ``ASSISTANT_LLM_FALLBACK_*``.
    """

    def read(name: str) -> str:
        return env.get(name, "").strip()

    provider = read("ASSISTANT_LLM_PROVIDER").lower()
    base_url, model, api_key = (
        read("ASSISTANT_LLM_BASE_URL"),
        read("ASSISTANT_LLM_MODEL"),
        read("ASSISTANT_LLM_API_KEY"),
    )
    explicit = any((provider, base_url, model, api_key))
    if explicit:
        if not provider:
            raise ConfigError(
                "ASSISTANT_LLM_PROVIDER is required when any ASSISTANT_LLM_* setting is set."
            )
        group = _resolve_connection("ASSISTANT_LLM", provider, base_url, model, api_key)
    else:
        group = global_group

    raw_tokens = read("ASSISTANT_LLM_MAX_TOKENS")
    max_tokens = int(raw_tokens) if raw_tokens else global_max_tokens
    if max_tokens < 1:
        raise ConfigError("ASSISTANT_LLM_MAX_TOKENS must be at least 1.")

    fallback = ("", "", "", "")
    fallback_provider = read("ASSISTANT_LLM_FALLBACK_PROVIDER").lower()
    if fallback_provider:
        fallback = _resolve_connection(
            "ASSISTANT_LLM_FALLBACK",
            fallback_provider,
            read("ASSISTANT_LLM_FALLBACK_BASE_URL"),
            read("ASSISTANT_LLM_FALLBACK_MODEL"),
            read("ASSISTANT_LLM_FALLBACK_API_KEY"),
        )
    return {
        "assistant_llm_provider": group[0],
        "assistant_llm_base_url": group[1],
        "assistant_llm_model": group[2],
        "assistant_llm_api_key": group[3],
        "assistant_llm_explicit": explicit,
        "assistant_llm_max_tokens": max_tokens,
        "assistant_llm_fallback_provider": fallback[0],
        "assistant_llm_fallback_base_url": fallback[1],
        "assistant_llm_fallback_model": fallback[2],
        "assistant_llm_fallback_api_key": fallback[3],
    }


@dataclass(frozen=True, slots=True)
class Config:
    """Runtime configuration for HelloMate."""

    bot_token: str
    timezone: ZoneInfo
    timezone_name: str
    greeting_text: str
    database_path: Path
    database_url: str
    log_level: str
    admin_user_ids: set[int]
    default_language: str
    greeting_hour: int
    conversation_starters_path: Path
    memory_window_size: int
    context_token_budget: int
    llm_provider: str
    llm_base_url: str
    llm_model: str
    llm_embedding_model: str
    llm_api_key: str = field(repr=False)
    llm_max_tokens: int
    llm_temperature: float
    llm_timeout_seconds: float
    llm_max_concurrency: int
    llm_max_retries: int
    # Ollama "think" flag for thinking-capable models (Qwen3.x). Off by default: the reply
    # budget is small, so hidden reasoning would consume it and leave the visible answer empty.
    llm_think: bool
    llm_fallback_provider: str
    llm_fallback_base_url: str
    llm_fallback_model: str
    llm_fallback_api_key: str = field(repr=False)
    reply_decision_shadow_enabled: bool
    risk_routing_canary_enabled: bool
    ai_replies_enabled: bool
    mini_app_url: str
    mini_app_dev: bool
    api_host: str
    api_port: int
    rag_chunk_size: int
    rag_top_k: int
    weather_city: str
    owner_name: str
    bot_name: str
    business_mode_enabled: bool
    reply_debounce_seconds: float
    summary_enabled: bool
    summary_refresh_interval: int
    summary_max_chars: int
    facts_enabled: bool
    facts_refresh_interval: int
    style_enabled: bool
    style_refresh_interval: int
    style_max_chars: int
    recall_enabled: bool
    recall_top_k: int
    recall_min_chars: int
    recall_min_score: float
    recall_backfill_batch: int
    # Self-hosted SearXNG for assistant web-search grounding (WI-3.16, ADR 0006). Empty = the
    # feature is off; the owner runs the SearXNG instance themselves (never provisioned here).
    searxng_base_url: str = ""
    # The assistant's own LLM group (ADR 0003). These hold the *resolved* values: when none of
    # ASSISTANT_LLM_PROVIDER/BASE_URL/MODEL/API_KEY is set they equal the global group.
    assistant_llm_provider: str = ""
    assistant_llm_base_url: str = ""
    assistant_llm_model: str = ""
    assistant_llm_api_key: str = field(default="", repr=False)
    assistant_llm_explicit: bool = False
    assistant_llm_max_tokens: int = 512
    assistant_llm_fallback_provider: str = ""
    assistant_llm_fallback_base_url: str = ""
    assistant_llm_fallback_model: str = ""
    assistant_llm_fallback_api_key: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> Config:
        """Build configuration from environment variables."""

        load_dotenv()

        bot_token = os.getenv("BOT_TOKEN", "").strip()
        if not bot_token:
            raise ConfigError("BOT_TOKEN is required. Set it in your .env file.")
        if ":" not in bot_token:
            raise ConfigError("BOT_TOKEN looks invalid. Use the token provided by BotFather.")

        timezone_name = os.getenv("TIMEZONE", "Europe/Minsk").strip() or "Europe/Minsk"
        try:
            timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ConfigError(f"Invalid TIMEZONE: {timezone_name}") from exc

        greeting_text = os.getenv("GREETING_TEXT", "Привет друг! Как ты)")
        database_path = Path(os.getenv("DATABASE_PATH", "/app/data/hellomate.db")).expanduser()
        database_url = os.getenv("DATABASE_URL", "").strip() or f"sqlite:///{database_path}"
        log_level = os.getenv("LOG_LEVEL", "INFO").upper()

        admin_raw = os.getenv("ADMIN_USER_IDS", "")
        try:
            admin_user_ids = _parse_admin_user_ids(admin_raw)
        except ValueError as exc:
            raise ConfigError("ADMIN_USER_IDS must be comma-separated integers.") from exc

        default_language = os.getenv("DEFAULT_LANGUAGE", "ru").strip() or "ru"
        greeting_hour = int(os.getenv("GREETING_HOUR", "9"))
        if not 0 <= greeting_hour <= 23:
            raise ConfigError("GREETING_HOUR must be between 0 and 23.")

        conversation_starters_path = Path(
            os.getenv("CONVERSATION_STARTERS", "data/starters.json")
        ).expanduser()
        memory_window_size = int(os.getenv("MEMORY_WINDOW_SIZE", "20"))
        context_token_budget = int(os.getenv("CONTEXT_TOKEN_BUDGET", "4000"))
        if context_token_budget < 256:
            raise ConfigError("CONTEXT_TOKEN_BUDGET must be at least 256.")

        llm_provider = os.getenv("LLM_PROVIDER", "ollama").strip().lower() or "ollama"
        if llm_provider not in GLOBAL_LLM_PROVIDERS:
            # Not an error yet: any other value has always meant "ollama", and a production
            # start must not break. Say so loudly instead.
            logger.warning(
                "LLM_PROVIDER=%r is not one of ollama, openai; it is treated as ollama.",
                llm_provider,
            )
        llm_base_url = os.getenv("LLM_BASE_URL", "http://localhost:11434").strip()
        llm_model = os.getenv("LLM_MODEL", DEFAULT_LLM_MODEL).strip() or DEFAULT_LLM_MODEL
        llm_embedding_model = os.getenv("LLM_EMBEDDING_MODEL", "bge-m3:latest").strip()
        llm_api_key = os.getenv("LLM_API_KEY", "").strip()
        llm_max_tokens = int(os.getenv("LLM_MAX_TOKENS", "512"))
        llm_temperature = float(os.getenv("LLM_TEMPERATURE", "0.7"))
        if not 0.0 <= llm_temperature <= 2.0:
            raise ConfigError("LLM_TEMPERATURE must be between 0.0 and 2.0.")
        llm_timeout_seconds = float(os.getenv("LLM_TIMEOUT_SECONDS", "60"))
        if llm_timeout_seconds <= 0:
            raise ConfigError("LLM_TIMEOUT_SECONDS must be positive.")
        llm_max_concurrency = int(os.getenv("LLM_MAX_CONCURRENCY", "4"))
        if llm_max_concurrency < 1:
            raise ConfigError("LLM_MAX_CONCURRENCY must be at least 1.")
        llm_max_retries = int(os.getenv("LLM_MAX_RETRIES", "1"))
        if llm_max_retries < 0:
            raise ConfigError("LLM_MAX_RETRIES must be >= 0.")
        llm_think = _parse_bool(os.getenv("LLM_THINK", ""), default=False)
        llm_fallback_provider = os.getenv("LLM_FALLBACK_PROVIDER", "").strip().lower()
        if llm_fallback_provider and llm_fallback_provider not in {"ollama", "openai"}:
            raise ConfigError("LLM_FALLBACK_PROVIDER must be ollama, openai, or empty.")
        llm_fallback_base_url = os.getenv("LLM_FALLBACK_BASE_URL", "").strip()
        llm_fallback_model = os.getenv("LLM_FALLBACK_MODEL", "").strip()
        llm_fallback_api_key = os.getenv("LLM_FALLBACK_API_KEY", "").strip()
        if llm_fallback_provider and not llm_fallback_model:
            raise ConfigError("LLM_FALLBACK_MODEL is required when a fallback is enabled.")
        assistant_llm = resolve_assistant_llm(
            os.environ,
            (llm_provider, llm_base_url, llm_model, llm_api_key),
            llm_max_tokens,
        )
        reply_decision_shadow_enabled = _parse_bool(
            os.getenv("REPLY_DECISION_SHADOW_ENABLED", "true"), default=True
        )
        risk_routing_canary_enabled = _parse_bool(os.getenv("RISK_ROUTING_CANARY_ENABLED", "false"))
        ai_replies_enabled = _parse_bool(os.getenv("AI_REPLIES_ENABLED", "false"))

        mini_app_url = os.getenv("MINI_APP_URL", "").strip()
        mini_app_dev = _parse_bool(os.getenv("MINI_APP_DEV", "false"))
        api_host = os.getenv("API_HOST", "0.0.0.0").strip() or "0.0.0.0"
        api_port = int(os.getenv("API_PORT", "8080"))
        rag_chunk_size = int(os.getenv("RAG_CHUNK_SIZE", "500"))
        rag_top_k = int(os.getenv("RAG_TOP_K", "3"))
        weather_city = os.getenv("WEATHER_CITY", "Minsk").strip() or "Minsk"
        owner_name = os.getenv("OWNER_NAME", "Owner").strip() or "Owner"
        bot_name = os.getenv("BOT_NAME", "HelloMate").strip() or "HelloMate"
        business_mode_enabled = _parse_bool(
            os.getenv("BUSINESS_MODE_ENABLED", "true"), default=True
        )
        reply_debounce_seconds = float(os.getenv("REPLY_DEBOUNCE_SECONDS", "5"))
        if reply_debounce_seconds < 0:
            raise ConfigError("REPLY_DEBOUNCE_SECONDS must be >= 0.")

        summary_enabled = _parse_bool(os.getenv("SUMMARY_ENABLED", "true"), default=True)
        summary_refresh_interval = int(os.getenv("SUMMARY_REFRESH_INTERVAL", "10"))
        if summary_refresh_interval < 1:
            raise ConfigError("SUMMARY_REFRESH_INTERVAL must be >= 1.")
        summary_max_chars = int(os.getenv("SUMMARY_MAX_CHARS", "800"))
        if summary_max_chars < 100:
            raise ConfigError("SUMMARY_MAX_CHARS must be >= 100.")

        facts_enabled = _parse_bool(os.getenv("FACTS_ENABLED", "true"), default=True)
        facts_refresh_interval = int(os.getenv("FACTS_REFRESH_INTERVAL", "5"))
        if facts_refresh_interval < 1:
            raise ConfigError("FACTS_REFRESH_INTERVAL must be >= 1.")

        style_enabled = _parse_bool(os.getenv("STYLE_ENABLED", "true"), default=True)
        style_refresh_interval = int(os.getenv("STYLE_REFRESH_INTERVAL", "5"))
        if style_refresh_interval < 1:
            raise ConfigError("STYLE_REFRESH_INTERVAL must be >= 1.")
        style_max_chars = int(os.getenv("STYLE_MAX_CHARS", "800"))
        if style_max_chars < 100:
            raise ConfigError("STYLE_MAX_CHARS must be >= 100.")

        recall_enabled = _parse_bool(os.getenv("RECALL_ENABLED", "true"), default=True)
        recall_top_k = int(os.getenv("RECALL_TOP_K", "3"))
        if recall_top_k < 1:
            raise ConfigError("RECALL_TOP_K must be >= 1.")
        recall_min_chars = int(os.getenv("RECALL_MIN_CHARS", "15"))
        if recall_min_chars < 1:
            raise ConfigError("RECALL_MIN_CHARS must be >= 1.")
        recall_min_score = float(os.getenv("RECALL_MIN_SCORE", "0.5"))
        if not 0.0 <= recall_min_score <= 1.0:
            raise ConfigError("RECALL_MIN_SCORE must be between 0.0 and 1.0.")
        recall_backfill_batch = int(os.getenv("RECALL_BACKFILL_BATCH", "50"))
        searxng_base_url = os.getenv("SEARXNG_BASE_URL", "").strip().rstrip("/")
        if recall_backfill_batch < 1:
            raise ConfigError("RECALL_BACKFILL_BATCH must be >= 1.")

        return cls(
            bot_token=bot_token,
            timezone=timezone,
            timezone_name=timezone_name,
            greeting_text=greeting_text,
            database_path=database_path,
            database_url=database_url,
            log_level=log_level,
            admin_user_ids=admin_user_ids,
            default_language=default_language,
            greeting_hour=greeting_hour,
            conversation_starters_path=conversation_starters_path,
            memory_window_size=memory_window_size,
            context_token_budget=context_token_budget,
            llm_provider=llm_provider,
            llm_base_url=llm_base_url,
            llm_model=llm_model,
            llm_embedding_model=llm_embedding_model,
            llm_api_key=llm_api_key,
            llm_max_tokens=llm_max_tokens,
            llm_temperature=llm_temperature,
            llm_timeout_seconds=llm_timeout_seconds,
            llm_max_concurrency=llm_max_concurrency,
            llm_max_retries=llm_max_retries,
            llm_think=llm_think,
            llm_fallback_provider=llm_fallback_provider,
            llm_fallback_base_url=llm_fallback_base_url,
            llm_fallback_model=llm_fallback_model,
            llm_fallback_api_key=llm_fallback_api_key,
            reply_decision_shadow_enabled=reply_decision_shadow_enabled,
            risk_routing_canary_enabled=risk_routing_canary_enabled,
            ai_replies_enabled=ai_replies_enabled,
            mini_app_url=mini_app_url,
            mini_app_dev=mini_app_dev,
            api_host=api_host,
            api_port=api_port,
            rag_chunk_size=rag_chunk_size,
            rag_top_k=rag_top_k,
            weather_city=weather_city,
            owner_name=owner_name,
            bot_name=bot_name,
            business_mode_enabled=business_mode_enabled,
            reply_debounce_seconds=reply_debounce_seconds,
            summary_enabled=summary_enabled,
            summary_refresh_interval=summary_refresh_interval,
            summary_max_chars=summary_max_chars,
            facts_enabled=facts_enabled,
            facts_refresh_interval=facts_refresh_interval,
            style_enabled=style_enabled,
            style_refresh_interval=style_refresh_interval,
            style_max_chars=style_max_chars,
            recall_enabled=recall_enabled,
            recall_top_k=recall_top_k,
            recall_min_chars=recall_min_chars,
            recall_min_score=recall_min_score,
            recall_backfill_batch=recall_backfill_batch,
            searxng_base_url=searxng_base_url,
            **assistant_llm,
        )
