"""``/assistant export`` and ``/assistant wipe [confirm]`` (WI-3.10)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import Config
from app.database.db import Database
from app.handlers import assistant as assistant_handlers
from app.main import build_application
from app.services.assistant_data_service import AssistantDataService, WipeSummary
from app.services.assistant_directive_service import AssistantDirectiveService
from app.services.assistant_memory_service import AssistantMemoryService
from app.services.assistant_service import AssistantService
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_service import AssistantTaskService
from app.services.memory_service import MemoryService
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock, FakeProfiles
from tests.test_config_llm import base_env  # noqa: F401  (fixture)
from tests.test_task_handlers import make_update, reply_of

OWNER = 100000001
NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


class Env:
    def __init__(self, db: Database) -> None:
        self.db = db
        settings_service = SettingsService(db.settings, "ru", 9)
        settings = AssistantSettings(settings_service)
        clock = FakeClock(NOW)
        self.assistant = AssistantService(
            repository=db.assistant_profiles,
            memory_service=MemoryService(db.memory, window_size=20),
            llm_service=MagicMock(),
            settings_service=settings_service,
            enabled=True,
        )
        self.tasks = AssistantTaskService(
            repository=db.assistant_tasks,
            settings=settings,
            profile_service=FakeProfiles(),
            clock=clock,
        )
        self.memory = AssistantMemoryService(
            repository=db.assistant_memories,
            embedding_service=None,
            settings=settings,
            clock=clock,
        )
        self.directives = AssistantDirectiveService(repository=db.assistant_directives, clock=clock)
        self.data_service = AssistantDataService(
            assistant_service=self.assistant,
            task_service=self.tasks,
            memory_service_assistant=self.memory,
            conversation_memory_service=MemoryService(db.memory, window_size=20),
            directive_service=self.directives,
            action_log=db.assistant_action_log,
        )
        self.context = MagicMock()
        self.context.bot.send_document = AsyncMock()
        self.context.bot_data = {
            "settings_service": settings_service,
            "admin_user_ids": {OWNER},
            "assistant_service": self.assistant,
            "assistant_data_service": self.data_service,
        }

    def activate(self, name: str = "english") -> int:
        profile = self.assistant.create_or_update(OWNER, name, "Ты учитель английского.")
        self.assistant.set_active(OWNER, profile.id)
        return profile.id


@pytest.fixture()
def env(tmp_path):
    with Database(f"sqlite:///{tmp_path / 'data_chat.db'}") as db:
        yield Env(db)


async def send(env: Env, text: str):
    """Run the command without assuming a ``reply_text`` call (export replies with a document)."""

    update = make_update(OWNER, text)
    await assistant_handlers.assistant_command(update, env.context)
    return update


async def run(env: Env, text: str) -> str:
    return reply_of(await send(env, text))[0]


# -- export ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_export_sends_a_json_document_with_the_owners_data(env) -> None:
    env.activate()
    env.tasks.create(OWNER, "задача", NOW, False, None, "command")

    update = await send(env, "/assistant export")

    update.effective_message.reply_text.assert_not_awaited()  # it replies with a document instead
    env.context.bot.send_document.assert_awaited_once()
    call = env.context.bot.send_document.await_args
    assert call.kwargs["filename"].startswith("assistant_export_")
    assert call.kwargs["filename"].endswith(".json")
    payload = json.loads(call.kwargs["document"].getvalue())
    assert payload["owner_id"] == OWNER
    assert [t["title"] for t in payload["tasks"]] == ["задача"]


@pytest.mark.asyncio
async def test_export_without_the_service_configured_says_so(env) -> None:
    del env.context.bot_data["assistant_data_service"]
    assert "Экспорт не сконфигурирован" in await run(env, "/assistant export")
    env.context.bot.send_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failing_export_never_crashes_the_handler(env) -> None:
    env.data_service.export = MagicMock(side_effect=RuntimeError("db locked"))
    text = await run(env, "/assistant export")
    assert "Не получилось собрать экспорт" in text
    env.context.bot.send_document.assert_not_awaited()


# -- wipe --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wipe_without_confirm_only_warns(env) -> None:
    env.activate()
    env.tasks.create(OWNER, "задача", NOW, False, None, "command")
    text = await run(env, "/assistant wipe")
    assert "wipe confirm" in text
    assert env.tasks.list_tasks(OWNER, include_closed=True) != []  # nothing was deleted yet


@pytest.mark.asyncio
async def test_wipe_confirm_actually_deletes_and_reports_counts(env) -> None:
    env.activate()
    env.tasks.create(OWNER, "задача", NOW, False, None, "command")
    text = await run(env, "/assistant wipe confirm")
    assert "Задач удалено: 1" in text
    assert env.tasks.list_tasks(OWNER, include_closed=True) == []


@pytest.mark.asyncio
async def test_wipe_confirm_is_case_insensitive(env) -> None:
    env.activate()
    env.tasks.create(OWNER, "задача", NOW, False, None, "command")
    await run(env, "/assistant wipe CONFIRM")
    assert env.tasks.list_tasks(OWNER, include_closed=True) == []


@pytest.mark.asyncio
async def test_wipe_without_the_service_configured_says_so(env) -> None:
    del env.context.bot_data["assistant_data_service"]
    assert "Очистка данных не сконфигурирована" in await run(env, "/assistant wipe confirm")


@pytest.mark.asyncio
async def test_wipe_reports_the_summary_from_the_service(env) -> None:
    env.data_service.wipe = MagicMock(
        return_value=WipeSummary(tasks=2, memories=3, directives=1, action_log=4, profiles_reset=1)
    )
    text = await run(env, "/assistant wipe confirm")
    assert all(str(n) in text for n in (2, 3, 1, 4))


@pytest.mark.asyncio
async def test_a_stranger_cannot_export_or_wipe(env) -> None:
    env.activate()
    env.context.bot_data["admin_user_ids"] = set()
    await send(env, "/assistant export")
    env.context.bot.send_document.assert_not_awaited()
    text = await run(env, "/assistant wipe confirm")
    assert "Задач" not in text


# -- wiring ------------------------------------------------------------------------------


def test_the_running_application_wires_export_and_wipe(base_env) -> None:  # noqa: F811
    base_env.setenv("ADMIN_USER_IDS", "100000001")
    config = Config.from_env()
    with Database(config.database_url) as db:
        application = build_application(config, db)
    assert isinstance(application.bot_data["assistant_data_service"], AssistantDataService)
    assert "assistant_retention_service" in application.bot_data
