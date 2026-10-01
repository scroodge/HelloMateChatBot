"""/remember notes wired into an assistant reply (WI-3.13): the same store the contacts

pillar already reads, since a note is saved under the owner's own Telegram id.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.assistant_context import AssistantContextCompiler
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_service import AssistantTaskService
from app.services.rag_service import RAGService
from app.services.settings_service import SettingsService
from tests.test_assistant_service import OWNER, _make
from tests.test_assistant_tasks import FakeClock, FakeProfiles

PERSONA = "Ты личный ассистент."
NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


def attach_context(svc, db) -> None:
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


def make_notes(return_value: str = "") -> RAGService:
    notes = RAGService(repository=MagicMock(), embedding_service=MagicMock())
    notes.retrieve_context = AsyncMock(return_value=return_value)
    return notes


@pytest.mark.asyncio
async def test_a_matching_note_is_cited_in_the_prompt(tmp_path) -> None:
    svc, _, llm, db = _make(tmp_path, reply_text="В Февраль отличная паста.")
    with db:
        attach_context(svc, db)
        notes = make_notes("Любимый ресторан — Февраль.")
        svc.attach_notes(notes)
        activate(svc)

        reply = await svc.reply(OWNER, "куда сходить поесть?")

        assert reply == "В Февраль отличная паста."
        notes.retrieve_context.assert_awaited_once_with(OWNER, "куда сходить поесть?")
        context_text = llm.complete.await_args.args[0][1]["content"]
        assert "Notes the owner saved with /remember:" in context_text
        assert "Любимый ресторан — Февраль." in context_text


@pytest.mark.asyncio
async def test_multiple_chunks_become_separate_bullets(tmp_path) -> None:
    svc, _, llm, db = _make(tmp_path)
    with db:
        attach_context(svc, db)
        notes = make_notes("Любимый ресторан — Февраль.\nДень рождения — 12 марта.")
        svc.attach_notes(notes)
        activate(svc)

        await svc.reply(OWNER, "что ты знаешь обо мне?")

        context_text = llm.complete.await_args.args[0][1]["content"]
        assert "- Любимый ресторан — Февраль." in context_text
        assert "- День рождения — 12 марта." in context_text


@pytest.mark.asyncio
async def test_no_matching_notes_add_nothing(tmp_path) -> None:
    svc, _, llm, db = _make(tmp_path)
    with db:
        attach_context(svc, db)
        notes = make_notes("")
        svc.attach_notes(notes)
        activate(svc)

        await svc.reply(OWNER, "что ты знаешь обо мне?")

        context_text = llm.complete.await_args.args[0][1]["content"]
        assert "Notes the owner saved with /remember:" not in context_text


@pytest.mark.asyncio
async def test_a_very_short_message_never_triggers_a_notes_lookup(tmp_path) -> None:
    svc, _, _, db = _make(tmp_path)
    with db:
        attach_context(svc, db)
        notes = make_notes("Любимый ресторан — Февраль.")
        svc.attach_notes(notes)
        activate(svc)

        await svc.reply(OWNER, "привет")  # one word: below MIN_RECALL_WORDS

        notes.retrieve_context.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failing_notes_lookup_never_breaks_the_reply(tmp_path) -> None:
    svc, _, llm, db = _make(tmp_path, reply_text="Отвечу без заметок.")
    with db:
        attach_context(svc, db)
        notes = RAGService(repository=MagicMock(), embedding_service=MagicMock())
        notes.retrieve_context = AsyncMock(side_effect=RuntimeError("db down"))
        svc.attach_notes(notes)
        activate(svc)

        assert await svc.reply(OWNER, "что ты знаешь обо мне?") == "Отвечу без заметок."
        context_text = llm.complete.await_args.args[0][1]["content"]
        assert "Notes the owner saved with /remember:" not in context_text


@pytest.mark.asyncio
async def test_without_attach_notes_behavior_is_unchanged(tmp_path) -> None:
    svc, _, llm, db = _make(tmp_path)
    with db:
        attach_context(svc, db)
        activate(svc)
        await svc.reply(OWNER, "что ты знаешь обо мне?")
        context_text = llm.complete.await_args.args[0][1]["content"]
        assert "Notes the owner saved with /remember:" not in context_text
