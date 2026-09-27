"""``/history search`` and ``/history expand`` (WI-1.4): the owner-facing command."""

from __future__ import annotations

import json
import re
import struct
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import Config
from app.database.db import Database
from app.handlers.history import history_command
from app.main import build_application
from app.services.assistant_history_service import AssistantHistoryService
from app.services.assistant_service import AssistantService
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_service import AssistantTaskService
from app.services.memory_service import MemoryService
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock, FakeProfiles
from tests.test_config_llm import base_env  # noqa: F401  (fixture)
from tests.test_task_handlers import local, make_update, reply_of

OWNER = 100000001
STRANGER = 100000009
PERSONA = "Ты учитель английского."
LOCALES = Path(__file__).resolve().parent.parent / "app" / "i18n" / "locales"


def pack(*values: float) -> bytes:
    return struct.pack(f"{len(values)}f", *values)


class Env:
    def __init__(self, db: Database) -> None:
        self.db = db
        settings_service = SettingsService(
            db.settings, default_language="ru", default_greeting_hour=9
        )
        self.settings = AssistantSettings(settings_service)
        self.clock = FakeClock(local(2026, 9, 26, 14, 0))
        self.embedder = MagicMock()
        self.memory_service = MemoryService(db.memory, window_size=20)
        self.history = AssistantHistoryService(
            memory_service=self.memory_service,
            embedding_service=self.embedder,
            top_k=3,
            min_score=0.4,
            min_chars=1,
        )
        self.assistant = AssistantService(
            repository=db.assistant_profiles,
            memory_service=self.memory_service,
            llm_service=MagicMock(),
            settings_service=settings_service,
            enabled=True,
        )
        self.tasks = AssistantTaskService(
            repository=db.assistant_tasks,
            settings=self.settings,
            profile_service=FakeProfiles(),
            clock=self.clock,
        )
        self.assistant.attach_history(self.history)
        self.context = MagicMock()
        self.context.args = []
        self.context.bot_data = {
            "settings_service": settings_service,
            "admin_user_ids": {OWNER},
            "assistant_service": self.assistant,
            "assistant_history_service": self.history,
            "assistant_task_service": self.tasks,
        }

    def activate(self, name: str = "english") -> int:
        profile = self.assistant.create_or_update(OWNER, name, PERSONA)
        self.assistant.set_active(OWNER, profile.id)
        return AssistantService.memory_key(profile.id)

    async def index(self, key: int, text: str, vector: bytes) -> int:
        message = self.memory_service.record_user_message(key, text)
        self.embedder.embed = AsyncMock(return_value=vector)
        await self.history.maybe_index(key)
        return message.id


@pytest.fixture()
def env(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'history_chat.db'}") as db:
        yield Env(db)


def command(text: str):
    parts = text.split()
    return parts[1:], make_update(OWNER, text)


async def run(env: Env, text: str) -> str:
    args, update = command(text)
    env.context.args = args
    await history_command(update, env.context)
    return reply_of(update)[0]


# -- no active profile / usage --------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_an_active_profile_history_says_so(env) -> None:
    assert "Нет активного профиля" in await run(env, "/history search что угодно")


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/history", "/history bogus", "/history search"])
async def test_malformed_commands_show_usage(env, text) -> None:
    env.activate()
    assert "Использование: /history" in await run(env, text)


@pytest.mark.asyncio
async def test_a_stranger_gets_only_the_admin_only_rejection(env) -> None:
    key = env.activate()
    await env.index(key, "хочу поехать в Японию", pack(1.0, 0.0, 0.0))
    args, update = command("/history search Япония")
    env.context.args = args
    update.effective_user.id = STRANGER
    await history_command(update, env.context)
    text = reply_of(update)[0]
    assert "Япония" not in text
    update.effective_message.reply_text.assert_awaited_once()


# -- search ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_with_no_match_says_so_and_names_the_query(env) -> None:
    key = env.activate()
    await env.index(key, "хочу поехать в Японию", pack(1.0, 0.0, 0.0))
    env.embedder.embed = AsyncMock(return_value=pack(0.0, 1.0, 0.0))
    text = await run(env, "/history search что-то совсем другое")
    assert "что-то совсем другое" in text and "Ничего похожего" in text


@pytest.mark.asyncio
async def test_search_lists_a_match_with_its_id_and_a_hint_to_expand(env) -> None:
    key = env.activate()
    message_id = await env.index(key, "хочу поехать в Японию весной", pack(1.0, 0.0, 0.0))
    env.embedder.embed = AsyncMock(return_value=pack(0.95, 0.05, 0.0))
    text = await run(env, "/history search поездка в Токио")
    assert f"#{message_id}" in text and "хочу поехать в Японию весной" in text
    assert "/history expand" in text


@pytest.mark.asyncio
async def test_a_long_match_is_shown_as_a_preview(env) -> None:
    key = env.activate()
    long_text = "хочу поехать в Японию весной " * 10
    await env.index(key, long_text, pack(1.0, 0.0, 0.0))
    env.embedder.embed = AsyncMock(return_value=pack(1.0, 0.0, 0.0))
    text = await run(env, "/history search Япония")
    assert "…" in text and long_text not in text


@pytest.mark.asyncio
async def test_search_never_finds_another_profiles_messages(env) -> None:
    other_key = env.activate("brainstorm")
    await env.index(other_key, "секрет другого профиля про Японию", pack(1.0, 0.0, 0.0))
    env.assistant.set_active(OWNER, None)
    key = env.activate("english")
    env.embedder.embed = AsyncMock(return_value=pack(1.0, 0.0, 0.0))
    text = await run(env, "/history search Япония")
    assert "секрет" not in text and "Ничего похожего" in text
    assert key != other_key


# -- expand ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_expand_shows_the_anchor_marked_and_its_neighbours(env) -> None:
    key = env.activate()
    env.memory_service.record_user_message(key, "первое")
    anchor = env.memory_service.record_user_message(key, "второе")
    env.memory_service.record_user_message(key, "третье")
    text = await run(env, f"/history expand {anchor.id}")
    lines = text.splitlines()
    assert any(line.startswith("» ") and "второе" in line for line in lines)
    assert any(line.startswith("- ") and "первое" in line for line in lines)
    assert any(line.startswith("- ") and "третье" in line for line in lines)


@pytest.mark.asyncio
async def test_expand_of_an_unknown_id_says_so(env) -> None:
    env.activate()
    assert "Такого сообщения" in await run(env, "/history expand 999999")


@pytest.mark.asyncio
async def test_expand_rejects_a_non_digit_argument_as_usage(env) -> None:
    env.activate()
    assert "Использование: /history" in await run(env, "/history expand abc")


# -- wiring and integration with AssistantService.reply --------------------------------------


def test_the_running_application_wires_history_search(base_env) -> None:  # noqa: F811
    base_env.setenv("ADMIN_USER_IDS", "100000001")
    config = Config.from_env()
    with Database(config.database_url) as db:
        application = build_application(config, db)
    history = application.bot_data["assistant_history_service"]
    assert isinstance(history, AssistantHistoryService)
    assert application.bot_data["assistant_service"].history is history
    # Shares contact recall's tuned threshold (same embedding model): a lower floor let clearly
    # unrelated messages through in practice (owner report, 2026-09-27).
    assert history.min_score == config.recall_min_score == 0.5
    assert history.top_k == config.recall_top_k


@pytest.mark.asyncio
async def test_reply_schedules_indexing_of_the_turn_just_recorded(env) -> None:
    key = env.activate()
    env.assistant.llm_service.complete = AsyncMock(return_value="ответ")
    env.history.schedule_index = MagicMock()
    await env.assistant.reply(OWNER, "привет")
    env.history.schedule_index.assert_called_once_with(key)


@pytest.mark.asyncio
async def test_a_failing_schedule_never_breaks_the_reply(env) -> None:
    env.activate()
    env.assistant.llm_service.complete = AsyncMock(return_value="ответ")
    env.history.schedule_index = MagicMock(side_effect=RuntimeError("boom"))
    assert await env.assistant.reply(OWNER, "привет") == "ответ"


# -- the words -----------------------------------------------------------------------------


def test_every_history_string_exists_in_both_languages_with_the_same_placeholders() -> None:
    ru = json.loads((LOCALES / "ru.json").read_text(encoding="utf-8"))
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    keys = {key for key in ru if key.startswith("history_")}
    assert keys and keys == {key for key in en if key.startswith("history_")}
    for key in keys:
        assert set(re.findall(r"{(\w+)}", ru[key])) == set(re.findall(r"{(\w+)}", en[key])), key
