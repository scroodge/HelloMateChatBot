"""Assistant history search (WI-1.4): indexing, search, expand, and profile isolation."""

from __future__ import annotations

import struct
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.db import Database
from app.services.assistant_history_service import AssistantHistoryService
from app.services.assistant_scope import AssistantScopeError, assistant_key
from app.services.embedding_service import EmbeddingService
from app.services.memory_service import MemoryService

PROFILE_A = assistant_key(7)
PROFILE_B = assistant_key(8)
CONTACT = 555000001


def pack(*values: float) -> bytes:
    return struct.pack(f"{len(values)}f", *values)


def make(tmp_path, *, top_k: int = 3, min_score: float = 0.4, min_chars: int = 5):
    db = Database(f"sqlite:///{tmp_path / 'history.db'}")
    db.open()
    memory = MemoryService(db.memory, window_size=5)
    embedding_service = MagicMock(spec=EmbeddingService)
    history = AssistantHistoryService(
        memory_service=memory,
        embedding_service=embedding_service,
        top_k=top_k,
        min_score=min_score,
        min_chars=min_chars,
        backfill_batch=10,
    )
    return db, memory, embedding_service, history


# -- indexing --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_maybe_index_embeds_the_owners_own_messages_only(tmp_path) -> None:
    db, memory, emb, history = make(tmp_path)
    with db:
        memory.record_user_message(PROFILE_A, "Хочу выучить испанский до лета")
        memory.record_assistant_message(PROFILE_A, "Отличная цель! С чего начнём?")
        emb.embed = AsyncMock(return_value=pack(1.0, 0.0, 0.0))

        await history.maybe_index(PROFILE_A)

        emb.embed.assert_awaited_once_with("Хочу выучить испанский до лета")
        assert memory.get_assistant_recall_watermark(PROFILE_A) > 0
        assert await history.search(PROFILE_A, "испанский") != []


@pytest.mark.asyncio
async def test_maybe_index_stops_on_the_first_embedding_failure_and_can_retry(tmp_path) -> None:
    db, memory, emb, history = make(tmp_path)
    with db:
        memory.record_user_message(PROFILE_A, "первое длинное сообщение")
        memory.record_user_message(PROFILE_A, "второе длинное сообщение")
        emb.embed = AsyncMock(side_effect=RuntimeError("model down"))

        await history.maybe_index(PROFILE_A)  # never raises
        assert memory.get_assistant_recall_watermark(PROFILE_A) == 0

        emb.embed = AsyncMock(return_value=pack(1.0, 0.0, 0.0))
        await history.maybe_index(PROFILE_A)
        assert memory.get_assistant_recall_watermark(PROFILE_A) > 0


def test_schedule_index_without_an_embedding_model_does_nothing(tmp_path) -> None:
    db, _, _, history = make(tmp_path)
    with db:
        history.embedding_service = None
        history.schedule_index(PROFILE_A)
        assert history._tasks == set()


@pytest.mark.asyncio
async def test_maybe_index_refuses_a_contact_id(tmp_path) -> None:
    _, _, _, history = make(tmp_path)
    with pytest.raises(AssistantScopeError):
        await history.maybe_index(CONTACT)


# -- search ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_finds_a_paraphrased_old_message_beyond_the_window(tmp_path) -> None:
    """The acceptance case: window_size=5, so an older message is gone from the live window."""

    db, memory, emb, history = make(tmp_path, top_k=1, min_score=0.5)
    with db:
        old = memory.record_user_message(PROFILE_A, "хочу поехать в Японию весной")
        emb.embed = AsyncMock(return_value=pack(1.0, 0.0, 0.0))
        await history.maybe_index(PROFILE_A)
        for i in range(6):  # push "Япония" out of the 5-message live window
            memory.record_user_message(PROFILE_A, f"заполняющее сообщение номер {i}")
            memory.record_assistant_message(PROFILE_A, "окей")

        assert memory.recent_messages(PROFILE_A)[0].content != old.content

        emb.embed = AsyncMock(return_value=pack(0.95, 0.05, 0.0))  # "путешествие в Токио"
        hits = await history.search(PROFILE_A, "путешествие в Токио")

        assert len(hits) == 1
        assert hits[0].message.content == "хочу поехать в Японию весной"
        assert hits[0].score > 0.9


@pytest.mark.asyncio
async def test_search_ignores_messages_below_the_score_floor(tmp_path) -> None:
    db, memory, emb, history = make(tmp_path, min_score=0.9)
    with db:
        memory.record_user_message(PROFILE_A, "хочу поехать в Японию")
        emb.embed = AsyncMock(return_value=pack(1.0, 0.0, 0.0))
        await history.maybe_index(PROFILE_A)

        emb.embed = AsyncMock(return_value=pack(0.5, 0.5, 0.0))  # cosine ~0.71, below the floor
        assert await history.search(PROFILE_A, "что-то отдалённо похожее") == []


@pytest.mark.asyncio
async def test_search_ranks_the_closer_match_first(tmp_path) -> None:
    db, memory, emb, history = make(tmp_path, top_k=2, min_score=0.0)
    with db:
        close = memory.record_user_message(PROFILE_A, "люблю итальянскую кухню")
        far = memory.record_user_message(PROFILE_A, "надо купить новые кроссовки")
        emb.embed = AsyncMock(side_effect=[pack(1.0, 0.0, 0.0), pack(0.2, 0.98, 0.0)])
        await history.maybe_index(PROFILE_A)

        emb.embed = AsyncMock(return_value=pack(0.9, 0.1, 0.0))
        hits = await history.search(PROFILE_A, "какая еда мне нравится")

        assert [h.message.content for h in hits] == [close.content, far.content]
        assert hits[0].score > hits[1].score


@pytest.mark.asyncio
async def test_search_never_crosses_into_another_profile_or_a_contact(tmp_path) -> None:
    db, memory, emb, history = make(tmp_path, min_score=0.0)
    with db:
        memory.record_user_message(PROFILE_B, "секрет профиля B про Японию")
        memory.record_user_message(CONTACT, "секрет контакта про Японию")
        emb.embed = AsyncMock(return_value=pack(1.0, 0.0, 0.0))
        await history.maybe_index(PROFILE_B)

        emb.embed = AsyncMock(return_value=pack(1.0, 0.0, 0.0))
        assert await history.search(PROFILE_A, "Япония") == []


@pytest.mark.asyncio
async def test_search_with_nothing_indexed_never_calls_the_model(tmp_path) -> None:
    _, _, emb, history = make(tmp_path)
    assert await history.search(PROFILE_A, "что угодно") == []
    emb.embed.assert_not_called()


@pytest.mark.asyncio
async def test_search_survives_a_dead_embedding_model(tmp_path) -> None:
    db, memory, emb, history = make(tmp_path)
    with db:
        memory.record_user_message(PROFILE_A, "хочу поехать в Японию")
        emb.embed = AsyncMock(return_value=pack(1.0, 0.0, 0.0))
        await history.maybe_index(PROFILE_A)

        emb.embed = AsyncMock(side_effect=RuntimeError("model down"))
        assert await history.search(PROFILE_A, "Япония") == []


@pytest.mark.asyncio
async def test_search_with_a_blank_query_returns_nothing(tmp_path) -> None:
    db, memory, emb, history = make(tmp_path)
    with db:
        memory.record_user_message(PROFILE_A, "хочу поехать в Японию")
        emb.embed = AsyncMock(return_value=pack(1.0, 0.0, 0.0))
        await history.maybe_index(PROFILE_A)
        assert await history.search(PROFILE_A, "   ") == []


@pytest.mark.asyncio
async def test_search_refuses_a_contact_id(tmp_path) -> None:
    _, _, _, history = make(tmp_path)
    with pytest.raises(AssistantScopeError):
        await history.search(CONTACT, "что угодно")


# -- expand ------------------------------------------------------------------------------


def test_expand_returns_the_anchor_with_context_on_each_side(tmp_path) -> None:
    db, memory, _, history = make(tmp_path)
    with db:
        ids = [memory.record_user_message(PROFILE_A, f"сообщение {i}").id for i in range(5)]
        around = history.expand(PROFILE_A, ids[2], before=1, after=1)
        assert [m.id for m in around] == ids[1:4]
        assert around[1].content == "сообщение 2"


def test_expand_clamps_at_the_edges_of_the_history(tmp_path) -> None:
    db, memory, _, history = make(tmp_path)
    with db:
        ids = [memory.record_user_message(PROFILE_A, f"сообщение {i}").id for i in range(3)]
        around = history.expand(PROFILE_A, ids[0], before=5, after=5)
        assert [m.id for m in around] == ids


def test_expand_of_an_unknown_id_is_empty(tmp_path) -> None:
    db, memory, _, history = make(tmp_path)
    with db:
        memory.record_user_message(PROFILE_A, "сообщение")
        assert history.expand(PROFILE_A, 999999) == []


def test_expand_never_reaches_into_another_profile_or_a_contact(tmp_path) -> None:
    db, memory, _, history = make(tmp_path)
    with db:
        theirs = memory.record_user_message(PROFILE_B, "чужое сообщение")
        contact_msg = memory.record_user_message(CONTACT, "сообщение контакта")
        assert history.expand(PROFILE_A, theirs.id) == []
        assert history.expand(PROFILE_A, contact_msg.id) == []
        # ...even though ids around it exist for PROFILE_A, expand must not fabricate a match.
        memory.record_user_message(PROFILE_A, "моё сообщение рядом по id")
        assert history.expand(PROFILE_A, theirs.id) == []


def test_expand_refuses_a_contact_id(tmp_path) -> None:
    _, _, _, history = make(tmp_path)
    with pytest.raises(AssistantScopeError):
        history.expand(CONTACT, 1)
