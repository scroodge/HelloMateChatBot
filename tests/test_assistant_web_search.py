"""Web search grounding wired into a reply (WI-3.16): a direct ask, cited, never breaking."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app.config import Config
from app.database.db import Database
from app.main import build_application
from app.services.assistant_context import AssistantContextCompiler
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_service import AssistantTaskService
from app.services.settings_service import SettingsService
from app.services.web_search_service import SearchResult, WebSearchService
from tests.test_assistant_service import OWNER, _make
from tests.test_assistant_tasks import FakeClock, FakeProfiles
from tests.test_config_llm import base_env  # noqa: F401  (fixture)

PERSONA = "Ты личный ассистент."
NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


def attach_context(svc, db) -> None:
    """The context compiler + task service, attached the way ``build_application`` does it."""

    settings = AssistantSettings(SettingsService(db.settings, "ru", 9))
    clock = FakeClock(NOW)
    tasks = AssistantTaskService(
        repository=db.assistant_tasks,
        settings=settings,
        profile_service=FakeProfiles(),
        clock=clock,
    )
    svc.attach_context(AssistantContextCompiler(), tasks, clock)


def activate(svc) -> int:
    profile = svc.create_or_update(OWNER, "assistant", PERSONA)
    svc.set_active(OWNER, profile.id)
    return profile.id


@pytest.mark.asyncio
async def test_a_direct_ask_triggers_a_search_and_the_result_is_cited_in_the_prompt(
    tmp_path,
) -> None:
    svc, _, llm, db = _make(tmp_path, reply_text="Курс примерно 3.2, см. источник.")
    with db:
        attach_context(svc, db)
        search = WebSearchService(base_url="http://searxng:8080")
        search.search = AsyncMock(
            return_value=[
                SearchResult(title="Курс доллара", url="https://example.com/usd", snippet="3.2 BYN")
            ]
        )
        svc.attach_search(search)
        activate(svc)

        reply = await svc.reply(OWNER, "какой сейчас курс доллара?")

        assert reply == "Курс примерно 3.2, см. источник."
        search.search.assert_awaited_once_with("какой сейчас курс доллара?")
        context_text = llm.complete.await_args.args[0][1]["content"]
        assert "Web search results:" in context_text
        assert "Курс доллара — 3.2 BYN (https://example.com/usd)" in context_text


@pytest.mark.asyncio
async def test_ordinary_chat_never_triggers_a_search(tmp_path) -> None:
    svc, _, llm, db = _make(tmp_path)
    with db:
        attach_context(svc, db)
        search = WebSearchService(base_url="http://searxng:8080")
        search.search = AsyncMock(return_value=[])
        svc.attach_search(search)
        activate(svc)

        await svc.reply(OWNER, "привет, как дела?")

        search.search.assert_not_awaited()
        context_text = llm.complete.await_args.args[0][1]["content"]
        assert "Web search results:\n" not in context_text


@pytest.mark.asyncio
async def test_a_disabled_search_service_is_never_called_even_for_a_direct_ask(tmp_path) -> None:
    svc, _, _, db = _make(tmp_path)
    with db:
        attach_context(svc, db)
        search = WebSearchService(base_url="")  # not configured
        search.search = AsyncMock(return_value=[])
        svc.attach_search(search)
        activate(svc)

        await svc.reply(OWNER, "какой сейчас курс доллара?")

        search.search.assert_not_awaited()  # the service's own .enabled check short-circuits


@pytest.mark.asyncio
async def test_a_failing_search_never_breaks_the_reply(tmp_path) -> None:
    svc, _, llm, db = _make(tmp_path, reply_text="Отвечу без интернета.")
    with db:
        attach_context(svc, db)
        search = WebSearchService(base_url="http://searxng:8080")
        search.search = AsyncMock(side_effect=RuntimeError("searxng is down"))
        svc.attach_search(search)
        activate(svc)

        assert await svc.reply(OWNER, "какой сейчас курс доллара?") == "Отвечу без интернета."
        context_text = llm.complete.await_args.args[0][1]["content"]
        assert "Web search results:\n" not in context_text


@pytest.mark.asyncio
async def test_without_attach_search_behaviour_is_unchanged(tmp_path) -> None:
    svc, _, llm, db = _make(tmp_path)
    with db:
        attach_context(svc, db)
        activate(svc)
        await svc.reply(OWNER, "какой сейчас курс доллара?")
        context_text = llm.complete.await_args.args[0][1]["content"]
        assert "Web search results:\n" not in context_text


def test_the_application_wires_web_search_disabled_by_default(base_env) -> None:  # noqa: F811
    base_env.setenv("ADMIN_USER_IDS", "100000001")
    config = Config.from_env()
    with Database(config.database_url) as db:
        application = build_application(config, db)
    search = application.bot_data["assistant_web_search_service"]
    assert isinstance(search, WebSearchService)
    assert search.enabled is False  # SEARXNG_BASE_URL is unset in the test env
    assert application.bot_data["assistant_service"].search is search


def test_the_running_application_enables_search_when_configured(base_env) -> None:  # noqa: F811
    base_env.setenv("ADMIN_USER_IDS", "100000001")
    base_env.setenv("SEARXNG_BASE_URL", "http://searxng:8080/")
    config = Config.from_env()
    assert config.searxng_base_url == "http://searxng:8080"  # trailing slash trimmed
    with Database(config.database_url) as db:
        application = build_application(config, db)
    search = application.bot_data["assistant_web_search_service"]
    assert search.enabled is True and search.base_url == "http://searxng:8080"
