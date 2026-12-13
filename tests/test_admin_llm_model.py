"""Admin endpoints for the Mini App chat-model picker."""

from __future__ import annotations

from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.admin_routes import create_admin_router
from app.services.llm_model_settings import LlmModelSettings

ADMIN_ID = 100000001
ENV_MODEL = "qwen2.5:14b"
NEW_MODEL = "qwen3.5:9b-offtech-16k"


class FakeSettings:
    def __init__(self, value: str = "") -> None:
        self.value = value

    def get_bot_setting(self, key: str, default: str = "") -> str:
        return self.value or default

    def set_bot_setting(self, key: str, value: str) -> str:
        self.value = value
        return value


class FakeProvider:
    provider_name = "ollama"

    def __init__(self, models: list[str], *, reachable: bool = True) -> None:
        self.models = models
        self.reachable = reachable

    async def list_models(self) -> list[str]:
        if not self.reachable:
            raise RuntimeError("server is offline")
        return self.models

    async def model_exists(self, model: str) -> bool:
        if not self.reachable:
            raise RuntimeError("server is offline")
        return model in self.models


def _client(store: FakeSettings, provider: FakeProvider) -> TestClient:
    app = FastAPI()
    app.include_router(
        create_admin_router(
            "123:abc",
            {ADMIN_ID},
            contacts=MagicMock(),
            profile_service=MagicMock(),
            mood_service=MagicMock(),
            memory_service=MagicMock(),
            settings_service=MagicMock(),
            persona_service=MagicMock(),
            reply_service=MagicMock(),
            greeting_service=MagicMock(),
            greeting_rules_service=MagicMock(),
            llm_model_settings=LlmModelSettings(store, ENV_MODEL),
            llm_model_provider=provider,
            mini_app_dev=True,
            dev_user_id=ADMIN_ID,
        ),
        prefix="/api",
    )
    return TestClient(app)


def test_get_reports_the_env_default_and_the_server_tags() -> None:
    client = _client(FakeSettings(""), FakeProvider([NEW_MODEL, "llama3.2:latest"]))
    data = client.get("/api/admin/llm/model").json()
    assert data["provider"] == "ollama"
    assert data["default_model"] == ENV_MODEL
    assert data["override"] == ""
    assert data["current_model"] == ENV_MODEL
    assert data["available"] == [NEW_MODEL, "llama3.2:latest"]
    assert data["exists"] is False  # the .env model is gone from that server


def test_put_switches_the_model_for_every_process_reading_the_setting() -> None:
    store = FakeSettings("")
    client = _client(store, FakeProvider([NEW_MODEL]))
    response = client.put("/api/admin/llm/model", json={"model": NEW_MODEL})
    assert response.status_code == 200
    body = response.json()
    assert body["current_model"] == NEW_MODEL
    assert body["exists"] is True

    # A second, independent reader stands in for the bot process: same DB, no restart.
    bot_process = LlmModelSettings(store, ENV_MODEL, ttl_seconds=0)
    assert bot_process.current() == NEW_MODEL


def test_put_rejects_an_unknown_tag_and_keeps_the_previous_choice() -> None:
    store = FakeSettings("")
    client = _client(store, FakeProvider([NEW_MODEL]))
    response = client.put("/api/admin/llm/model", json={"model": "qwen9:does-not-exist"})
    assert response.status_code == 422
    assert "не найдена" in response.json()["detail"]
    assert store.value == ""


def test_put_rejects_a_tag_with_whitespace() -> None:
    store = FakeSettings("")
    client = _client(store, FakeProvider([NEW_MODEL]))
    response = client.put("/api/admin/llm/model", json={"model": "  two words  "})
    assert response.status_code == 422
    assert store.value == ""


def test_put_with_an_empty_model_clears_the_override() -> None:
    store = FakeSettings(NEW_MODEL)
    client = _client(store, FakeProvider([NEW_MODEL]))
    response = client.put("/api/admin/llm/model", json={"model": ""})
    assert response.status_code == 200
    assert response.json()["current_model"] == ENV_MODEL
    assert store.value == ""


def test_a_quiet_server_degrades_instead_of_failing() -> None:
    client = _client(FakeSettings(""), FakeProvider([], reachable=False))
    data = client.get("/api/admin/llm/model").json()
    assert data["available"] == []
    assert data["exists"] is None

    store = FakeSettings("")
    client = _client(store, FakeProvider([], reachable=False))
    response = client.put("/api/admin/llm/model", json={"model": NEW_MODEL})
    assert response.status_code == 200
    assert response.json()["exists"] is None  # saved, but unverified
    assert store.value == NEW_MODEL
