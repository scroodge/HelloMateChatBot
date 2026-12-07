"""The Mini App chat-model override: resolution, sanitizing, cache and failures."""

from __future__ import annotations

import pytest

from app.services.llm_model_settings import (
    LLM_MODEL_SETTING,
    LlmModelSettings,
    sanitize_model_name,
)

ENV_MODEL = "qwen2.5:14b"
MINI_APP_MODEL = "qwen3.5:9b-offtech-16k"


class FakeSettings:
    """Minimal ``SettingsService`` stand-in backed by a dict."""

    def __init__(self, value: str = "", *, fail_get: bool = False) -> None:
        self.value = value
        self.fail_get = fail_get
        self.get_calls = 0
        self.writes: list[tuple[str, str]] = []

    def get_bot_setting(self, key: str, default: str = "") -> str:
        self.get_calls += 1
        if self.fail_get:
            raise RuntimeError("database is locked")
        assert key == LLM_MODEL_SETTING
        return self.value or default

    def set_bot_setting(self, key: str, value: str) -> str:
        assert key == LLM_MODEL_SETTING
        self.value = value
        self.writes.append((key, value))
        return value


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("qwen3.5:9b-offtech-16k", "qwen3.5:9b-offtech-16k"),
        ("  llama3.2  ", "llama3.2"),
        ("", ""),
        ("   ", ""),
        (None, ""),
        ("two words", ""),
        ("tab\there", ""),
        ("x" * 129, ""),
    ],
)
def test_sanitize_model_name(raw: str | None, expected: str) -> None:
    assert sanitize_model_name(raw) == expected


def test_the_env_default_is_used_without_an_override() -> None:
    settings = LlmModelSettings(FakeSettings(""), ENV_MODEL)
    assert settings.override() == ""
    assert settings.current() == ENV_MODEL


def test_the_mini_app_override_wins() -> None:
    settings = LlmModelSettings(FakeSettings(MINI_APP_MODEL), ENV_MODEL)
    assert settings.current() == MINI_APP_MODEL


def test_a_junk_stored_value_falls_back_to_the_env_default() -> None:
    settings = LlmModelSettings(FakeSettings("not a model tag"), ENV_MODEL)
    assert settings.current() == ENV_MODEL


def test_the_override_is_cached_for_the_ttl() -> None:
    store = FakeSettings(MINI_APP_MODEL)
    now = [0.0]
    settings = LlmModelSettings(store, ENV_MODEL, ttl_seconds=5.0, clock=lambda: now[0])

    assert settings.current() == MINI_APP_MODEL
    store.value = "another:1"  # written by the API process
    assert settings.current() == MINI_APP_MODEL  # still cached
    assert store.get_calls == 1

    now[0] = 5.1
    assert settings.current() == "another:1"
    assert store.get_calls == 2


def test_a_broken_settings_read_never_raises() -> None:
    settings = LlmModelSettings(FakeSettings(fail_get=True), ENV_MODEL)
    assert settings.current() == ENV_MODEL


def test_set_persists_and_updates_the_cache() -> None:
    store = FakeSettings("")
    settings = LlmModelSettings(store, ENV_MODEL)

    assert settings.set(MINI_APP_MODEL) == MINI_APP_MODEL
    assert store.writes == [(LLM_MODEL_SETTING, MINI_APP_MODEL)]
    assert settings.current() == MINI_APP_MODEL
    assert store.get_calls == 0  # the cache was updated in place


def test_set_with_an_empty_value_clears_the_override() -> None:
    store = FakeSettings(MINI_APP_MODEL)
    settings = LlmModelSettings(store, ENV_MODEL)

    assert settings.set("") == ENV_MODEL
    assert store.writes == [(LLM_MODEL_SETTING, "")]
    assert settings.override() == ""
