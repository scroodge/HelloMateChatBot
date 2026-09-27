"""Assistant data export and wipe (WI-3.10): what's included, what's cleared, contact isolation."""

from __future__ import annotations

import json
import struct
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from app.database.db import Database
from app.services.assistant_data_service import AssistantDataService, to_json
from app.services.assistant_directive_service import AssistantDirectiveService
from app.services.assistant_memory_service import AssistantMemoryService
from app.services.assistant_service import AssistantService
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_service import AssistantTaskService
from app.services.memory_service import MemoryService
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock, FakeProfiles

OWNER = 100000001
OTHER = 100000002
CONTACT = 555000001
NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


def local(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=ZoneInfo("Europe/Minsk")).astimezone(UTC)


@pytest.fixture()
def env(tmp_path):
    with Database(f"sqlite:///{tmp_path / 'data_service.db'}") as db:
        settings_service = SettingsService(db.settings, "ru", 9)
        settings = AssistantSettings(settings_service)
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
            settings=settings,
            profile_service=FakeProfiles(),
            clock=clock,
            runs=db.assistant_task_runs,
        )
        memory = AssistantMemoryService(
            repository=db.assistant_memories,
            embedding_service=None,
            settings=settings,
            clock=clock,
        )
        directives = AssistantDirectiveService(repository=db.assistant_directives, clock=clock)
        conversation_memory = MemoryService(db.memory, window_size=20)
        data_service = AssistantDataService(
            assistant_service=assistant,
            task_service=tasks,
            memory_service_assistant=memory,
            conversation_memory_service=conversation_memory,
            directive_service=directives,
            action_log=db.assistant_action_log,
            task_runs=db.assistant_task_runs,
        )
        yield data_service, assistant, tasks, memory, directives, conversation_memory, db


def make_profile(assistant: AssistantService, name: str = "english") -> int:
    profile = assistant.create_or_update(OWNER, name, "Ты учитель английского.")
    return profile.id


# -- export ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_export_includes_every_kind_of_data(env) -> None:
    data_service, assistant, tasks, memory, directives, conversation_memory, db = env
    profile_id = make_profile(assistant)
    key = assistant.memory_key(profile_id)
    tasks.create(OWNER, "Позвонить маме", local(2026, 9, 28, 9, 0), False, None, "command")
    await memory.remember(OWNER, "Дочь зовут Варя", source="user_confirmed", permanence="permanent")
    directives.add(OWNER, profile_id, "Отвечай кратко")
    conversation_memory.record_user_message(key, "привет")
    conversation_memory.record_assistant_message(key, "привет!", authored_by="bot")
    db.assistant_action_log.add(
        owner_id=OWNER, run_id="r1", kind="task", action_type="send", outcome="executed", now=NOW
    )
    recurring = tasks.create(OWNER, "зарядка", local(2026, 9, 27, 9, 0), False, "daily", "command")
    tasks.complete(OWNER, recurring.id)

    payload = data_service.export(OWNER)

    assert payload["owner_id"] == OWNER
    assert [p["name"] for p in payload["profiles"]] == ["english"]
    assert [t["title"] for t in payload["tasks"]] == ["Позвонить маме", "зарядка"]
    assert [m["content"] for m in payload["memories"]["items"]] == ["Дочь зовут Варя"]
    assert payload["directives"]["english"][0]["content"] == "Отвечай кратко"
    assert [m["content"] for m in payload["conversation_history"]["english"]["messages"]] == [
        "привет",
        "привет!",
    ]
    assert len(payload["action_log"]["items"]) == 1
    assert len(payload["task_runs"]["items"]) == 1
    assert payload["task_runs"]["items"][0]["status"] == "done"
    assert "exported_at" in payload


def test_export_with_nothing_stored_is_still_valid_and_empty(env) -> None:
    data_service, assistant, *_ = env
    make_profile(assistant)
    payload = data_service.export(OWNER)
    assert payload["tasks"] == [] and payload["memories"]["items"] == []
    assert payload["action_log"]["items"] == []
    assert payload["task_runs"]["items"] == []


@pytest.mark.asyncio
async def test_export_is_serializable_to_json_without_raw_embeddings(env) -> None:
    data_service, assistant, _, memory, *_ = env
    make_profile(assistant)
    vector = struct.pack("3f", 1.0, 0.0, 0.0)
    embedder = MagicMock()
    embedder.model = "test-embed"
    embedder.embed = AsyncMock(return_value=vector)
    memory.embedding_service = embedder

    await memory.remember(OWNER, "факт с вектором", source="auto_captured")
    parsed = json.loads(to_json(data_service.export(OWNER)))
    stored = parsed["memories"]["items"][0]
    assert stored["embedding"] is None  # a raw vector is never exported
    assert stored["embedding_model"] == "test-embed"


def test_export_never_sees_another_owners_data(env) -> None:
    data_service, assistant, tasks, memory, directives, conversation_memory, db = env
    make_profile(assistant)
    other_profile = assistant.create_or_update(OTHER, "english", "persona")
    tasks.create(OTHER, "чужая задача", local(2026, 9, 28, 9, 0), False, None, "command")
    conversation_memory.record_user_message(assistant.memory_key(other_profile.id), "чужой текст")
    recurring = tasks.create(
        OTHER, "чужая зарядка", local(2026, 9, 28, 9, 0), False, "daily", "command"
    )
    tasks.complete(OTHER, recurring.id)

    payload = data_service.export(OWNER)
    assert payload["tasks"] == []
    assert payload["task_runs"]["items"] == []
    assert payload["conversation_history"] == {"english": {"messages": [], "truncated": False}}


# -- wipe --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wipe_clears_everything_but_keeps_the_profile(env) -> None:
    data_service, assistant, tasks, memory, directives, conversation_memory, db = env
    profile_id = make_profile(assistant)
    key = assistant.memory_key(profile_id)
    tasks.create(OWNER, "задача", local(2026, 9, 28, 9, 0), False, None, "command")
    await memory.remember(OWNER, "факт", source="user_confirmed", permanence="permanent")
    directives.add(OWNER, profile_id, "директива")
    conversation_memory.record_user_message(key, "привет")
    db.assistant_action_log.add(
        owner_id=OWNER, run_id="r1", kind="task", action_type="send", outcome="executed", now=NOW
    )
    recurring = tasks.create(OWNER, "зарядка", local(2026, 9, 27, 9, 0), False, "daily", "command")
    tasks.complete(OWNER, recurring.id)

    summary = data_service.wipe(OWNER)

    assert (
        summary.tasks,
        summary.memories,
        summary.directives,
        summary.action_log,
        summary.task_runs,
    ) == (2, 1, 1, 1, 1)
    assert summary.profiles_reset == 1
    assert tasks.list_tasks(OWNER, include_closed=True) == []
    assert memory.list_memories(OWNER) == []
    assert directives.list_for_profile(OWNER, profile_id) == []
    assert db.assistant_action_log.list_for_owner(OWNER) == []
    assert db.assistant_task_runs.list_for_owner(OWNER) == []
    assert conversation_memory.recent_messages(key) == []
    # The profile itself survives: name and persona are not part of a wipe.
    assert [p.name for p in assistant.list_profiles(OWNER)] == ["english"]


def test_wipe_clears_every_profiles_history_not_just_the_active_one(env) -> None:
    data_service, assistant, *_, conversation_memory, db = env
    first = make_profile(assistant, "english")
    second = assistant.create_or_update(OWNER, "brainstorm", "persona").id

    conversation_memory.record_user_message(assistant.memory_key(first), "a")
    conversation_memory.record_user_message(assistant.memory_key(second), "b")

    data_service.wipe(OWNER)

    assert conversation_memory.recent_messages(assistant.memory_key(first)) == []
    assert conversation_memory.recent_messages(assistant.memory_key(second)) == []


@pytest.mark.asyncio
async def test_wipe_leaves_another_owners_assistant_data_intact(env) -> None:
    data_service, assistant, tasks, memory, directives, conversation_memory, db = env
    make_profile(assistant)
    other_profile = assistant.create_or_update(OTHER, "english", "persona")
    tasks.create(OTHER, "чужая задача", local(2026, 9, 28, 9, 0), False, None, "command")
    await memory.remember(OTHER, "чужой факт", source="user_confirmed", permanence="permanent")
    directives.add(OTHER, other_profile.id, "чужая директива")
    other_key = assistant.memory_key(other_profile.id)
    conversation_memory.record_user_message(other_key, "чужой текст")
    other_recurring = tasks.create(
        OTHER, "чужая зарядка", local(2026, 9, 27, 9, 0), False, "daily", "command"
    )
    tasks.complete(OTHER, other_recurring.id)

    data_service.wipe(OWNER)

    assert [t.title for t in tasks.list_tasks(OTHER, include_closed=True)] == [
        "чужая задача",
        "чужая зарядка",
    ]
    assert [m.content for m in memory.list_memories(OTHER)] == ["чужой факт"]
    assert [d.content for d in directives.list_for_profile(OTHER, other_profile.id)] == [
        "чужая директива"
    ]
    assert [m.content for m in conversation_memory.recent_messages(other_key)] == ["чужой текст"]
    assert len(tasks.run_history(OTHER, other_recurring.id)[1]) == 1


def test_wipe_leaves_contact_data_intact(env) -> None:
    """The acceptance criterion: wipe never reaches a contact's own conversation history."""

    data_service, assistant, *_, conversation_memory, db = env
    make_profile(assistant)
    conversation_memory.record_user_message(CONTACT, "сообщение контакта")

    data_service.wipe(OWNER)

    assert [m.content for m in conversation_memory.recent_messages(CONTACT)] == [
        "сообщение контакта"
    ]


def test_wipe_with_no_profile_at_all_still_clears_owner_level_rows(env) -> None:
    data_service, assistant, tasks, *_ = env
    tasks.create(OWNER, "задача без профиля", local(2026, 9, 28, 9, 0), False, None, "command")
    summary = data_service.wipe(OWNER)
    assert summary.tasks == 1 and summary.profiles_reset == 0
    assert tasks.list_tasks(OWNER, include_closed=True) == []


# -- to_json -------------------------------------------------------------------------------


def test_to_json_round_trips_and_drops_bytes() -> None:
    payload = {"when": NOW, "raw": b"\x00\x01", "text": "ok"}
    parsed = json.loads(to_json(payload))
    assert parsed["when"] == NOW.isoformat() and parsed["raw"] is None and parsed["text"] == "ok"
