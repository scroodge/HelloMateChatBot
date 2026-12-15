"""Per-pillar LLM settings (WI-1.1, ADR 0003): resolution, factory, wiring and isolation."""

from __future__ import annotations

import logging
import os
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.config import DEFAULT_LLM_MODEL, Config, ConfigError, resolve_assistant_llm
from app.database.db import Database
from app.main import _close_llm_providers, build_application
from app.services.llm.anthropic_provider import AnthropicProvider
from app.services.llm.factory import build_fallback_llm_provider, build_llm_provider
from app.services.llm.ollama_provider import OllamaProvider
from app.services.llm.openai_provider import OpenAIProvider

GLOBAL = ("ollama", "http://ollama.test:11434", "contact-model", "")
CONTACT_KEY = "contact-secret-key-111"
ASSISTANT_KEY = "assistant-secret-key-222"


def resolve(env: dict[str, str], group=GLOBAL, max_tokens: int = 512) -> dict[str, object]:
    return resolve_assistant_llm(env, group, max_tokens)


def group_of(result: dict[str, object]) -> tuple:
    names = ("provider", "base_url", "model", "api_key")
    return tuple(result[f"assistant_llm_{name}"] for name in names)


# -- resolution --------------------------------------------------------------------------


def test_nothing_set_inherits_the_global_group_unchanged() -> None:
    result = resolve({})
    assert result["assistant_llm_explicit"] is False
    assert group_of(result) == GLOBAL
    assert result["assistant_llm_max_tokens"] == 512
    assert result["assistant_llm_fallback_provider"] == ""


def test_an_openai_global_group_is_inherited_with_its_key() -> None:
    group = ("openai", "https://api.openai.com", "gpt-x", CONTACT_KEY)
    result = resolve({}, group)
    assert group_of(result) == group


OLLAMA_ENV = {
    "ASSISTANT_LLM_PROVIDER": "ollama",
    "ASSISTANT_LLM_MODEL": "llama3",
    "ASSISTANT_LLM_BASE_URL": "http://a:1",
}
OPENAI_ENV = {
    "ASSISTANT_LLM_PROVIDER": "openai",
    "ASSISTANT_LLM_MODEL": "gpt-x",
    "ASSISTANT_LLM_API_KEY": "k",
}
ANTHROPIC_ENV = {
    "ASSISTANT_LLM_PROVIDER": "Anthropic",
    "ASSISTANT_LLM_MODEL": "claude-x",
    "ASSISTANT_LLM_API_KEY": "k",
}
OPENROUTER_ENV = {
    "ASSISTANT_LLM_PROVIDER": "openai",
    "ASSISTANT_LLM_BASE_URL": "https://openrouter.ai/api",
    "ASSISTANT_LLM_MODEL": "anthropic/claude-x",
    "ASSISTANT_LLM_API_KEY": "k",
}


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        (OLLAMA_ENV, ("ollama", "http://a:1", "llama3", "")),
        (OPENAI_ENV, ("openai", "https://api.openai.com", "gpt-x", "k")),
        (ANTHROPIC_ENV, ("anthropic", "https://api.anthropic.com", "claude-x", "k")),
        (OPENROUTER_ENV, ("openai", "https://openrouter.ai/api", "anthropic/claude-x", "k")),
    ],
)
def test_an_explicit_group_uses_its_own_values_and_provider_defaults(env, expected) -> None:
    result = resolve(env)
    assert result["assistant_llm_explicit"] is True
    assert group_of(result) == expected


def test_an_explicit_anthropic_group_never_inherits_the_global_url_or_model() -> None:
    result = resolve(ANTHROPIC_ENV)
    assert "ollama.test" not in str(result["assistant_llm_base_url"])
    assert result["assistant_llm_model"] != "contact-model"


@pytest.mark.parametrize(
    "env",
    [
        {"ASSISTANT_LLM_MODEL": "claude-x"},  # provider missing
        {"ASSISTANT_LLM_API_KEY": "k"},  # only a key
        {"ASSISTANT_LLM_BASE_URL": "https://x.test"},  # only a URL
        {"ASSISTANT_LLM_PROVIDER": "anthropic", "ASSISTANT_LLM_API_KEY": "k"},  # no model
        {"ASSISTANT_LLM_PROVIDER": "ollama", "ASSISTANT_LLM_MODEL": "m"},  # ollama needs a URL
        {"ASSISTANT_LLM_PROVIDER": "openai", "ASSISTANT_LLM_MODEL": "m"},  # cloud needs a key
        {"ASSISTANT_LLM_PROVIDER": "anthropic", "ASSISTANT_LLM_MODEL": "m"},
        {
            "ASSISTANT_LLM_PROVIDER": "gemini",
            "ASSISTANT_LLM_MODEL": "m",
            "ASSISTANT_LLM_API_KEY": "k",
        },
    ],
)
def test_an_incomplete_or_invalid_explicit_group_is_a_configuration_error(env) -> None:
    with pytest.raises(ConfigError):
        resolve(env)


def test_max_tokens_inherits_or_overrides_and_must_be_positive() -> None:
    assert resolve({}, max_tokens=300)["assistant_llm_max_tokens"] == 300
    assert resolve({"ASSISTANT_LLM_MAX_TOKENS": "2000"})["assistant_llm_max_tokens"] == 2000
    with pytest.raises(ConfigError):
        resolve({"ASSISTANT_LLM_MAX_TOKENS": "0"})


def test_the_global_fallback_is_not_inherited() -> None:
    env = {
        "LLM_FALLBACK_PROVIDER": "openai",
        "LLM_FALLBACK_MODEL": "gpt-x",
        "LLM_FALLBACK_API_KEY": "k",
    }
    assert resolve(env)["assistant_llm_fallback_provider"] == ""


def test_the_assistant_fallback_comes_only_from_its_own_variables() -> None:
    env = {
        "ASSISTANT_LLM_FALLBACK_PROVIDER": "anthropic",
        "ASSISTANT_LLM_FALLBACK_MODEL": "claude-x",
        "ASSISTANT_LLM_FALLBACK_API_KEY": "k",
    }
    result = resolve(env)
    assert result["assistant_llm_explicit"] is False  # the primary group is still inherited
    assert result["assistant_llm_provider"] == "ollama"
    assert result["assistant_llm_fallback_provider"] == "anthropic"
    assert result["assistant_llm_fallback_base_url"] == "https://api.anthropic.com"


@pytest.mark.parametrize(
    "env",
    [
        {"ASSISTANT_LLM_FALLBACK_PROVIDER": "anthropic"},  # model missing
        {"ASSISTANT_LLM_FALLBACK_PROVIDER": "openai", "ASSISTANT_LLM_FALLBACK_MODEL": "m"},
        {"ASSISTANT_LLM_FALLBACK_PROVIDER": "bard", "ASSISTANT_LLM_FALLBACK_MODEL": "m"},
        {"ASSISTANT_LLM_FALLBACK_PROVIDER": "ollama", "ASSISTANT_LLM_FALLBACK_MODEL": "m"},
    ],
)
def test_an_invalid_assistant_fallback_is_a_configuration_error(env) -> None:
    with pytest.raises(ConfigError):
        resolve(env)


# -- Config.from_env ---------------------------------------------------------------------


@pytest.fixture()
def base_env(monkeypatch, tmp_path):
    monkeypatch.setattr("app.config.load_dotenv", lambda *a, **k: None)
    for key in list(os.environ):
        if key.startswith(("LLM_", "ASSISTANT_LLM_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("BOT_TOKEN", "123456:TESTTOKEN")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "cfg.db"))
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("LLM_BASE_URL", "http://ollama.test:11434")
    monkeypatch.setenv("LLM_MODEL", "contact-model")
    return monkeypatch


def make_config(base_env, **env) -> Config:
    for key, value in env.items():
        base_env.setenv(key, value)
    return Config.from_env()


def test_from_env_inherits_by_default(base_env) -> None:
    config = Config.from_env()
    assert config.assistant_llm_explicit is False
    assert (config.assistant_llm_provider, config.assistant_llm_model) == (
        "ollama",
        "contact-model",
    )


@pytest.mark.parametrize("raw_value", [None, "", "   "])
def test_from_env_uses_default_llm_model_when_unset_or_blank(base_env, raw_value) -> None:
    if raw_value is None:
        base_env.delenv("LLM_MODEL", raising=False)
    else:
        base_env.setenv("LLM_MODEL", raw_value)
    config = Config.from_env()
    assert DEFAULT_LLM_MODEL == "qwen3.5:9b-offtech-v1"
    assert config.llm_model == DEFAULT_LLM_MODEL
    assert config.assistant_llm_model == DEFAULT_LLM_MODEL


def test_default_llm_model_keeps_runtime_settings_override(base_env) -> None:
    base_env.delenv("LLM_MODEL", raising=False)
    base_env.setenv("ADMIN_USER_IDS", "100000001")
    config = Config.from_env()
    with Database(config.database_url) as db:
        application = build_application(config, db)
        llm_model_settings = application.bot_data["llm_model_settings"]
        contact_provider = application.bot_data["reply_service"].llm_service.provider
        assistant_provider = application.bot_data["assistant_service"].llm_service.provider

        assert llm_model_settings.default_model == DEFAULT_LLM_MODEL
        assert contact_provider.resolve_model() == DEFAULT_LLM_MODEL
        assert assistant_provider.resolve_model() == DEFAULT_LLM_MODEL

        llm_model_settings.set("qwen3.5:9b-offtech-16k")
        assert contact_provider.resolve_model() == "qwen3.5:9b-offtech-16k"
        assert assistant_provider.resolve_model() == "qwen3.5:9b-offtech-16k"

        llm_model_settings.set("")
        assert contact_provider.resolve_model() == DEFAULT_LLM_MODEL
        assert assistant_provider.resolve_model() == DEFAULT_LLM_MODEL


def test_an_unknown_global_provider_only_warns_and_keeps_meaning_ollama(base_env, caplog) -> None:
    base_env.setenv("LLM_PROVIDER", "gemini")
    with caplog.at_level(logging.WARNING, logger="app.config"):
        config = Config.from_env()
    assert config.llm_provider == "gemini"  # unchanged: no production start can break
    assert "LLM_PROVIDER" in caplog.text and "treated as ollama" in caplog.text
    assert isinstance(build_llm_provider(config), OllamaProvider)


def test_a_known_global_provider_does_not_warn(base_env, caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="app.config"):
        Config.from_env()
    assert "LLM_PROVIDER" not in caplog.text


def test_secrets_are_not_in_the_config_repr(base_env) -> None:
    text = repr(
        make_config(
            base_env,
            LLM_API_KEY=CONTACT_KEY,
            ASSISTANT_LLM_PROVIDER="anthropic",
            ASSISTANT_LLM_MODEL="claude-x",
            ASSISTANT_LLM_API_KEY=ASSISTANT_KEY,
        )
    )
    assert CONTACT_KEY not in text and ASSISTANT_KEY not in text


# -- factory -----------------------------------------------------------------------------


def test_inherited_assistant_provider_is_a_separate_instance_without_contact_stops(
    base_env,
) -> None:
    config = make_config(base_env)
    contacts = build_llm_provider(config)
    assistant = build_llm_provider(config, "assistant")
    assert isinstance(contacts, OllamaProvider) and isinstance(assistant, OllamaProvider)
    assert contacts is not assistant and assistant.model == contacts.model == "contact-model"
    assert contacts._stop == list(OllamaProvider._STOP)  # contacts unchanged
    assert assistant._stop == []


def test_an_explicit_anthropic_assistant_leaves_contacts_on_ollama(base_env) -> None:
    config = make_config(
        base_env,
        ASSISTANT_LLM_PROVIDER="anthropic",
        ASSISTANT_LLM_MODEL="claude-x",
        ASSISTANT_LLM_API_KEY=ASSISTANT_KEY,
        ASSISTANT_LLM_MAX_TOKENS="900",
    )
    assistant = build_llm_provider(config, "assistant")
    contacts = build_llm_provider(config)
    assert isinstance(assistant, AnthropicProvider) and assistant.max_tokens == 900
    assert assistant.base_url == "https://api.anthropic.com" and assistant.model == "claude-x"
    assert isinstance(contacts, OllamaProvider) and contacts.model == "contact-model"
    assert contacts.max_tokens == 512  # the assistant limit does not leak into contacts


def test_an_explicit_openai_compatible_assistant_has_no_stop_sequences(base_env) -> None:
    config = make_config(
        base_env,
        ASSISTANT_LLM_PROVIDER="openai",
        ASSISTANT_LLM_BASE_URL="https://openrouter.ai/api",
        ASSISTANT_LLM_MODEL="some/model",
        ASSISTANT_LLM_API_KEY=ASSISTANT_KEY,
    )
    assistant = build_llm_provider(config, "assistant")
    assert isinstance(assistant, OpenAIProvider) and assistant._stop == []
    assert assistant.base_url == "https://openrouter.ai/api"


def test_fallbacks_are_per_pillar(base_env) -> None:
    config = make_config(
        base_env,
        LLM_FALLBACK_PROVIDER="openai",
        LLM_FALLBACK_MODEL="gpt-x",
        LLM_FALLBACK_API_KEY=CONTACT_KEY,
    )
    assert isinstance(build_fallback_llm_provider(config), OpenAIProvider)
    assert build_fallback_llm_provider(config, "assistant") is None  # not inherited

    config = make_config(
        base_env,
        ASSISTANT_LLM_FALLBACK_PROVIDER="anthropic",
        ASSISTANT_LLM_FALLBACK_MODEL="claude-x",
        ASSISTANT_LLM_FALLBACK_API_KEY=ASSISTANT_KEY,
    )
    assert isinstance(build_fallback_llm_provider(config, "assistant"), AnthropicProvider)


# -- wiring and isolation ----------------------------------------------------------------


@pytest.fixture()
def application(base_env):
    base_env.setenv("ASSISTANT_LLM_PROVIDER", "anthropic")
    base_env.setenv("ASSISTANT_LLM_MODEL", "claude-x")
    base_env.setenv("ASSISTANT_LLM_API_KEY", ASSISTANT_KEY)
    base_env.setenv("ADMIN_USER_IDS", "100000001")
    config = Config.from_env()
    with Database(config.database_url) as db:
        yield build_application(config, db)


def test_the_assistant_service_gets_its_own_llm_service_and_contacts_keep_theirs(
    application,
) -> None:
    assistant_llm = application.bot_data["assistant_service"].llm_service
    contact_llm = application.bot_data["reply_service"].llm_service
    assert isinstance(assistant_llm.provider, AnthropicProvider)
    assert isinstance(contact_llm.provider, OllamaProvider)
    assert assistant_llm is not contact_llm and contact_llm.provider.model == "contact-model"


def test_an_explicit_assistant_provider_needs_no_priority_gate(application) -> None:
    """WI-2.4: a dedicated backend (this fixture sets ASSISTANT_LLM_PROVIDER=anthropic) means

    contact and assistant calls can never contend, so nothing is gated.
    """

    assistant_llm = application.bot_data["assistant_service"].llm_service
    contact_llm = application.bot_data["reply_service"].llm_service
    assert assistant_llm.priority_gate is None and contact_llm.priority_gate is None


def test_an_inherited_assistant_provider_shares_a_priority_gate(base_env) -> None:
    """WI-2.4: with no ASSISTANT_LLM_* override, both groups resolve to the same backend, so

    both LLMService instances must share one gate (the object identity is what matters: it is
    how a contact call and a waiting assistant call actually coordinate).
    """

    base_env.setenv("ADMIN_USER_IDS", "100000001")
    config = Config.from_env()
    with Database(config.database_url) as db:
        application = build_application(config, db)
    assistant_llm = application.bot_data["assistant_service"].llm_service
    contact_llm = application.bot_data["reply_service"].llm_service
    assert assistant_llm.priority_gate is not None
    assert assistant_llm.priority_gate is contact_llm.priority_gate
    assert assistant_llm.is_assistant is True and contact_llm.is_assistant is False


@pytest.mark.asyncio
async def test_contact_calls_never_reach_the_assistant_provider(application, monkeypatch) -> None:
    result = MagicMock(
        text="ответ",
        provider="ollama",
        model="m",
        response_id=None,
        input_tokens=None,
        output_tokens=None,
        cached_tokens=None,
        finish_reason=None,
    )
    assistant_generate = AsyncMock()
    monkeypatch.setattr(AnthropicProvider, "generate", assistant_generate)
    contact_generate = AsyncMock(return_value=result)
    monkeypatch.setattr(OllamaProvider, "generate", contact_generate)

    contact_llm = application.bot_data["reply_service"].llm_service
    await contact_llm.complete([{"role": "user", "content": "привет"}], purpose="reply")
    assistant_generate.assert_not_awaited()
    contact_generate.assert_awaited_once()


def test_every_provider_is_registered_for_shutdown(application) -> None:
    providers = application.bot_data["llm_providers_to_close"]
    assert {type(p) for p in providers} == {OllamaProvider, AnthropicProvider}


@pytest.mark.asyncio
async def test_shutdown_closes_all_providers_and_survives_a_failing_close() -> None:
    good, bad, plain = MagicMock(), MagicMock(), object()
    good.aclose = AsyncMock()
    bad.aclose = AsyncMock(side_effect=RuntimeError("boom"))
    app = MagicMock()
    app.bot_data = {"llm_providers_to_close": [bad, good, plain]}
    await _close_llm_providers(app)  # must not raise
    good.aclose.assert_awaited_once()
    bad.aclose.assert_awaited_once()


def test_the_application_registers_the_shutdown_hook(application) -> None:
    assert application.post_shutdown is not None


def test_building_the_application_logs_no_secret(base_env, caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        config = make_config(
            base_env,
            LLM_API_KEY=CONTACT_KEY,
            ASSISTANT_LLM_PROVIDER="anthropic",
            ASSISTANT_LLM_MODEL="claude-x",
            ASSISTANT_LLM_API_KEY=ASSISTANT_KEY,
        )
        with Database(config.database_url) as db:
            build_application(config, db)
    assert CONTACT_KEY not in caplog.text and ASSISTANT_KEY not in caplog.text


@pytest.mark.asyncio
async def test_a_real_assistant_call_reaches_only_the_anthropic_endpoint(
    base_env, monkeypatch
) -> None:
    config = make_config(
        base_env,
        ASSISTANT_LLM_PROVIDER="anthropic",
        ASSISTANT_LLM_MODEL="claude-x",
        ASSISTANT_LLM_API_KEY=ASSISTANT_KEY,
    )
    urls: list[str] = []

    class Client:
        async def post(self, url, **kwargs):
            urls.append(url)
            request = httpx.Request("POST", url)
            body = {"content": [{"type": "text", "text": "привет"}], "usage": {}}
            return httpx.Response(200, request=request, json=body)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: Client())
    provider = build_llm_provider(config, "assistant")
    text = await provider.complete(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    )
    assert text == "привет" and urls == ["https://api.anthropic.com/v1/messages"]
