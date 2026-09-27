"""``/assistant directive add|list|del`` (WI-3.7) and its effect on a reply's context."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import Config
from app.database.db import Database
from app.handlers import assistant as assistant_handlers
from app.main import build_application
from app.services.assistant_context import AssistantContextCompiler
from app.services.assistant_directive_service import (
    MAX_DIRECTIVES_PER_PROFILE,
    AssistantDirectiveService,
)
from app.services.assistant_service import AssistantService
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_service import AssistantTaskService
from app.services.memory_service import MemoryService
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock, FakeProfiles
from tests.test_config_llm import base_env  # noqa: F401  (fixture)
from tests.test_task_handlers import make_update, reply_of

OWNER = 100000001
PERSONA = "Ты учитель английского."
NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


def make_assistant(db: Database) -> tuple[AssistantService, FakeClock]:
    """An AssistantService with context attached, the way ``build_application`` does it."""

    settings_service = SettingsService(db.settings, "ru", 9)
    clock = FakeClock(NOW)
    assistant = AssistantService(
        repository=db.assistant_profiles,
        memory_service=MemoryService(db.memory, window_size=20),
        llm_service=MagicMock(),
        settings_service=settings_service,
        enabled=True,
    )
    tasks = AssistantTaskService(
        repository=db.assistant_tasks,
        settings=AssistantSettings(settings_service),
        profile_service=FakeProfiles(),
        clock=clock,
    )
    assistant.attach_context(AssistantContextCompiler(), tasks, clock)
    return assistant, clock


class Env:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.assistant, self.clock = make_assistant(db)
        self.directives = AssistantDirectiveService(
            repository=db.assistant_directives, clock=self.clock
        )
        self.assistant.attach_directives(self.directives)
        self.context = MagicMock()
        self.context.bot_data = {
            "settings_service": SettingsService(db.settings, "ru", 9),
            "admin_user_ids": {OWNER},
            "assistant_service": self.assistant,
            "assistant_directive_service": self.directives,
        }

    def activate(self, name: str = "english") -> int:
        profile = self.assistant.create_or_update(OWNER, name, PERSONA)
        self.assistant.set_active(OWNER, profile.id)
        return profile.id


@pytest.fixture()
def env(tmp_path):
    with Database(f"sqlite:///{tmp_path / 'directives_chat.db'}") as db:
        yield Env(db)


async def run(env: Env, text: str) -> str:
    update = make_update(OWNER, text)
    await assistant_handlers.assistant_command(update, env.context)
    return reply_of(update)[0]


# -- add/list/del ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_an_active_profile_directive_add_says_so(env) -> None:
    assert "Сначала включи профиль" in await run(env, "/assistant directive add Отвечай кратко")


@pytest.mark.asyncio
async def test_add_then_list_then_delete(env) -> None:
    env.activate()
    text = await run(env, "/assistant directive add Отвечай кратко")
    assert "✅ Добавлено" in text and "Отвечай кратко" in text
    directive_id = int(text.split("#")[1].split(")")[0])

    listing = await run(env, "/assistant directive list")
    assert f"#{directive_id} Отвечай кратко" in listing

    assert "🗑 Удалено" in await run(env, f"/assistant directive del {directive_id}")
    assert "пока нет директив" in await run(env, "/assistant directive list")


@pytest.mark.asyncio
async def test_deleting_an_unknown_id_says_so(env) -> None:
    env.activate()
    assert "Такой директивы нет" in await run(env, "/assistant directive del 999999")


@pytest.mark.asyncio
async def test_add_without_text_shows_usage(env) -> None:
    env.activate()
    assert "Укажи текст" in await run(env, "/assistant directive add")


@pytest.mark.asyncio
async def test_the_per_profile_cap_surfaces_as_an_error(env) -> None:
    env.activate()
    for i in range(MAX_DIRECTIVES_PER_PROFILE):
        await run(env, f"/assistant directive add директива {i}")
    text = await run(env, "/assistant directive add одна лишняя")
    assert "Ошибка" in text and str(MAX_DIRECTIVES_PER_PROFILE) in text


@pytest.mark.asyncio
async def test_directives_are_isolated_per_profile(env) -> None:
    env.activate("english")
    await run(env, "/assistant directive add только для english")
    env.activate("brainstorm")
    listing = await run(env, "/assistant directive list")
    assert "пока нет директив" in listing and "только для english" not in listing


@pytest.mark.asyncio
async def test_a_stranger_cannot_manage_directives(env) -> None:
    env.activate()
    env.context.bot_data["admin_user_ids"] = set()
    text = await run(env, "/assistant directive add чужая директива")
    assert "чужая директива" not in text


# -- effect on a reply -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_directive_reaches_the_reply_context(env) -> None:
    profile_id = env.activate()
    env.directives.add(OWNER, profile_id, "Отвечай только по-английски")
    env.assistant.llm_service.complete = AsyncMock(return_value="Sure!")

    await env.assistant.reply(OWNER, "привет")

    context_text = env.assistant.llm_service.complete.await_args.args[0][1]["content"]
    assert "Standing instructions from the owner:\n- Отвечай только по-английски" in context_text


@pytest.mark.asyncio
async def test_without_attach_directives_behaviour_is_unchanged(tmp_path) -> None:
    with Database(f"sqlite:///{tmp_path / 'no_directives.db'}") as db:
        assistant, _ = make_assistant(db)
        assistant.llm_service.complete = AsyncMock(return_value="ответ")
        profile = assistant.create_or_update(OWNER, "english", PERSONA)
        assistant.set_active(OWNER, profile.id)

        await assistant.reply(OWNER, "привет")
        context_text = assistant.llm_service.complete.await_args.args[0][1]["content"]
        assert "Standing instructions" not in context_text


# -- wiring ------------------------------------------------------------------------------


def test_the_running_application_wires_directives(base_env) -> None:  # noqa: F811
    base_env.setenv("ADMIN_USER_IDS", "100000001")
    config = Config.from_env()
    with Database(config.database_url) as db:
        application = build_application(config, db)
    directives = application.bot_data["assistant_directive_service"]
    assert isinstance(directives, AssistantDirectiveService)
    assert application.bot_data["assistant_service"].directives is directives
