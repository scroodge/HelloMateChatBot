"""Assistant memory (WI-1.3): storage, write rules, recall-time conflicts, eviction, isolation."""

from __future__ import annotations

import struct
from datetime import UTC, datetime, timedelta

import pytest

from app.database.db import Database
from app.services.assistant_memory_rules import (
    is_question_only,
    looks_secret,
    skip_reason,
)
from app.services.assistant_memory_service import (
    CONFLICT_MARK,
    AssistantMemoryService,
)
from app.services.assistant_settings import AssistantSettings
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock

OWNER = 100000001
OTHER = 100000002
T0 = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


def vec(*values: float) -> bytes:
    return struct.pack(f"{len(values)}f", *values)


class FakeEmbedder:
    """Maps a text to a fixed vector; an unknown text is a test bug, so it fails loudly."""

    def __init__(self, vectors: dict[str, tuple[float, ...]], model: str = "embed-a") -> None:
        self.vectors = vectors
        self.model = model
        self.broken = False
        self.calls: list[str] = []

    async def embed(self, text: str) -> bytes:
        self.calls.append(text)
        if self.broken:
            raise RuntimeError("embedding model is down")
        return vec(*self.vectors[text])


@pytest.fixture()
def env(tmp_path):
    with Database(f"sqlite:///{tmp_path / 'memory.db'}") as db:
        settings = AssistantSettings(SettingsService(db.settings, "ru", 9))
        clock = FakeClock(T0)
        embedder = FakeEmbedder({})
        service = AssistantMemoryService(
            repository=db.assistant_memories,
            embedding_service=embedder,
            settings=settings,
            clock=clock,
        )
        yield service, embedder, clock, settings, db


# -- the deterministic rules --------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "мой пароль от почты hunter2",
        "my password is hunter2",
        "api key sk-abcdefghijklmnopqrstuvwx",
        "номер карты 4111 1111 1111 1111",
        "токен бота 123456:ABCdefGHIjklMNOpqrsTUVwxyz0123456789",
        "seed phrase: apple pear",
        "iban BY13NBRB3600900000002Z00AB00",
        "ключ eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9abcdef",
    ],
)
def test_secrets_are_recognised(text) -> None:
    assert looks_secret(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "мою дочь зовут Варя",
        "I prefer short answers",
        "звони мне после 19:00",
        "мой номер 555-12-34",
    ],
)
def test_ordinary_facts_are_not_secrets(text) -> None:
    assert looks_secret(text) is False


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("", "empty"),
        ("/memory", "command"),
        ("мой пароль hunter2 запомни", "secret"),
        ("напомни завтра позвонить маме", "task"),
        ("remind me to call mom", "task"),
        ("ок", "too_short"),
        ("привет как дела", "chatter"),
        ("спасибо большое тебе", "chatter"),
        ("как приготовить борщ?", "question"),
        ("x" * 1001, "too_long"),
    ],
)
def test_messages_that_never_reach_the_model(text, reason) -> None:
    assert skip_reason(text) == reason


def test_a_statement_with_a_question_mark_inside_is_not_question_only() -> None:
    assert is_question_only("Что делать?") is True
    assert is_question_only("У меня дочь Варя. Что ей подарить?") is False
    assert skip_reason("У меня дочь Варя. Что ей подарить?") is None
    assert skip_reason("Мою дочь зовут Варя") is None


# -- storing --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_memory_is_stored_with_its_provenance(env) -> None:
    service, embedder, _, _, _ = env
    embedder.vectors["Дочь зовут Варя"] = (1, 0, 0)
    result = await service.remember(
        OWNER, "  Дочь  зовут Варя ", source="auto_captured", category="person"
    )
    memory = result.memory
    assert result.stored and memory.content == "Дочь зовут Варя"
    assert (memory.permanence, memory.source, memory.category) == (
        "transient",
        "auto_captured",
        "person",
    )
    assert (memory.embedding_model, memory.embedding_dim) == ("embed-a", 3)
    assert memory.profile_id is None and memory.created_at == T0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "status"),
    [("", "empty"), ("пароль от wifi 12345678", "secret"), ("а" * 301, "too_long")],
)
async def test_refused_writes_store_nothing(env, text, status) -> None:
    service, embedder, _, _, db = env
    result = await service.remember(OWNER, text, source="user_confirmed", permanence="permanent")
    assert result.status == status and result.memory is None
    assert db.assistant_memories.count_active(OWNER) == 0
    assert embedder.calls == []  # a secret is never even sent to the embedding model


@pytest.mark.asyncio
async def test_a_near_duplicate_is_skipped_and_a_different_fact_is_stored(env) -> None:
    service, embedder, _, _, db = env
    embedder.vectors.update(
        {
            "Любит чай": (1, 0, 0),
            "Обожает чай": (0.9, 0.1, 0),  # cosine 0.994
            "Любит кофе": (0.8, 0.6, 0),  # cosine 0.80 to the first: below the 0.85 band
        }
    )
    kind = {"source": "auto_captured", "category": "preference"}
    first = await service.remember(OWNER, "Любит чай", **kind)
    same = await service.remember(OWNER, "Обожает чай", **kind)
    other = await service.remember(OWNER, "Любит кофе", **kind)
    assert same.status == "duplicate" and same.memory.id == first.memory.id
    assert other.stored
    assert db.assistant_memories.count_active(OWNER) == 2


@pytest.mark.asyncio
async def test_dedup_is_per_category(env) -> None:
    service, embedder, _, _, db = env
    embedder.vectors.update({"Варя": (1, 0, 0), "Варя, дочь": (1, 0, 0)})
    await service.remember(OWNER, "Варя", source="auto_captured", category="person")
    second = await service.remember(OWNER, "Варя, дочь", source="auto_captured", category="fact")
    assert second.stored and db.assistant_memories.count_active(OWNER) == 2


@pytest.mark.asyncio
async def test_writes_are_append_only_the_text_is_never_overwritten(env) -> None:
    service, embedder, _, _, db = env
    embedder.vectors.update({"Живёт в Минске": (1, 0, 0), "Живёт в Гродно": (0, 1, 0)})
    await service.remember(OWNER, "Живёт в Минске", source="auto_captured", category="fact")
    await service.remember(OWNER, "Живёт в Гродно", source="auto_captured", category="fact")
    assert {m.content for m in db.assistant_memories.list_active(OWNER)} == {
        "Живёт в Минске",
        "Живёт в Гродно",
    }


@pytest.mark.asyncio
async def test_an_explicit_remember_promotes_an_existing_auto_memory_but_keeps_its_text(
    env,
) -> None:
    service, embedder, clock, _, _ = env
    embedder.vectors.update({"Любит чай": (1, 0, 0), "Любит чай очень": (1, 0, 0)})
    auto = await service.remember(OWNER, "Любит чай", source="auto_captured")
    clock.set(T0 + timedelta(hours=1))
    promoted = await service.remember(
        OWNER, "Любит чай очень", source="user_confirmed", permanence="permanent"
    )
    assert promoted.status == "promoted" and promoted.memory.id == auto.memory.id
    assert promoted.memory.content == "Любит чай"
    assert (promoted.memory.source, promoted.memory.permanence) == ("user_confirmed", "permanent")
    again = await service.remember(OWNER, "Любит чай", source="auto_captured")
    assert again.status == "duplicate"  # a weaker write never lowers the row
    assert again.memory.source == "user_confirmed"


@pytest.mark.asyncio
async def test_when_the_embedding_model_is_down_writes_still_work_with_an_exact_dedup(env) -> None:
    service, embedder, _, _, db = env
    embedder.broken = True
    first = await service.remember(OWNER, "Дочь зовут Варя", source="user_confirmed")
    again = await service.remember(OWNER, "дочь зовут варя", source="user_confirmed")
    assert first.stored and first.memory.embedding is None and first.memory.embedding_model is None
    assert again.status == "duplicate"
    assert db.assistant_memories.count_active(OWNER) == 1


# -- recall ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recall_ranks_by_similarity_and_ignores_unrelated_facts(env) -> None:
    service, embedder, _, _, _ = env
    embedder.vectors.update(
        {
            "Дочь зовут Варя": (1, 0, 0),
            "Работает врачом": (0, 1, 0),
            "как зовут дочь": (0.9, 0.1, 0),
        }
    )
    await service.remember(OWNER, "Дочь зовут Варя", source="auto_captured", category="person")
    await service.remember(OWNER, "Работает врачом", source="auto_captured", category="fact")
    found = await service.recall(OWNER, "как зовут дочь")
    assert [r.memory.content for r in found] == ["Дочь зовут Варя"]
    assert 0.9 < found[0].similarity <= 1.0


@pytest.mark.asyncio
async def test_recall_counts_are_bumped_and_boost_the_ranking(env) -> None:
    service, embedder, clock, _, db = env
    embedder.vectors.update(
        {"факт один": (1, 0, 0), "факт два": (0, 1, 0), "запрос": (0.7, 0.7, 0)}
    )
    one = await service.remember(OWNER, "факт один", source="auto_captured", category="a")
    two = await service.remember(OWNER, "факт два", source="auto_captured", category="b")
    for _ in range(7):  # log2(8) * 0.02 = 0.06
        db.assistant_memories.touch_recalled(OWNER, [two.memory.id], clock.now())
    found = await service.recall(OWNER, "запрос")
    assert [r.memory.id for r in found] == [two.memory.id, one.memory.id]
    assert db.assistant_memories.get(OWNER, one.memory.id).recall_count == 1
    assert db.assistant_memories.get(OWNER, two.memory.id).recall_count == 8


@pytest.mark.asyncio
async def test_the_higher_source_wins_a_conflict_and_the_loser_is_marked(env) -> None:
    service, embedder, _, _, _ = env
    embedder.vectors.update(
        {
            "Любит чай": (0.8, 0.6, 0),
            "Любит кофе": (0.8, -0.6, 0),
            "что пьёт": (1, 0, 0),
        }
    )
    tea = await service.remember(
        OWNER, "Любит чай", source="user_confirmed", permanence="permanent", category="preference"
    )
    coffee = await service.remember(
        OWNER, "Любит кофе", source="auto_captured", category="preference"
    )
    found = {r.memory.id: r for r in await service.recall(OWNER, "что пьёт")}
    assert found[tea.memory.id].authoritative and not found[tea.memory.id].conflicted
    assert found[coffee.memory.id].conflicted and not found[coffee.memory.id].authoritative
    assert found[coffee.memory.id].conflicts_with == (tea.memory.id,)
    lines = service.context_lines(list(found.values()))
    assert "Любит кофе" + CONFLICT_MARK in lines and "Любит чай" in lines


@pytest.mark.asyncio
async def test_on_equal_sources_the_newer_fact_wins(env) -> None:
    service, embedder, clock, _, _ = env
    embedder.vectors.update(
        {"Живёт в Минске": (0.8, 0.6, 0), "Живёт в Гродно": (0.8, -0.6, 0), "где живёт": (1, 0, 0)}
    )
    old = await service.remember(OWNER, "Живёт в Минске", source="auto_captured", category="fact")
    clock.set(T0 + timedelta(days=30))
    new = await service.remember(OWNER, "Живёт в Гродно", source="auto_captured", category="fact")
    found = {r.memory.id: r for r in await service.recall(OWNER, "где живёт")}
    assert found[old.memory.id].conflicted and found[new.memory.id].authoritative


@pytest.mark.asyncio
async def test_facts_of_different_categories_never_conflict(env) -> None:
    service, embedder, _, _, _ = env
    embedder.vectors.update(
        {"Любит чай": (0.8, 0.6, 0), "Любит кофе": (0.8, -0.6, 0), "q": (1, 0, 0)}
    )
    await service.remember(OWNER, "Любит чай", source="auto_captured", category="a")
    await service.remember(OWNER, "Любит кофе", source="auto_captured", category="b")
    assert not any(r.conflicted for r in await service.recall(OWNER, "q"))


@pytest.mark.asyncio
async def test_recall_survives_a_dead_embedding_model_with_the_permanent_facts(env) -> None:
    service, embedder, _, _, _ = env
    embedder.vectors.update({"важный факт": (1, 0, 0), "случайный факт": (0, 1, 0)})
    await service.remember(OWNER, "важный факт", source="user_confirmed", permanence="permanent")
    await service.remember(OWNER, "случайный факт", source="auto_captured")
    embedder.broken = True
    found = await service.recall(OWNER, "что-нибудь")
    assert [r.memory.content for r in found] == ["важный факт"]


@pytest.mark.asyncio
async def test_vectors_from_another_model_are_not_compared(env) -> None:
    service, embedder, _, _, _ = env
    embedder.vectors.update({"старый факт": (1, 0, 0), "запрос": (1, 0, 0)})
    await service.remember(OWNER, "старый факт", source="auto_captured")
    embedder.model = "embed-b"  # the model was changed: the stored vector is meaningless now
    assert await service.recall(OWNER, "запрос") == []


@pytest.mark.asyncio
async def test_recall_with_nothing_stored_does_not_call_the_model(env) -> None:
    service, embedder, _, _, _ = env
    assert await service.recall(OWNER, "запрос") == []
    assert embedder.calls == []


# -- eviction ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_transient_pool_is_capped_and_the_stalest_goes_first(env) -> None:
    service, embedder, clock, settings, db = env
    settings.set("assistant_memory_max_transient", OWNER, "2")
    for index, text in enumerate(["факт а", "факт б", "факт в"]):
        embedder.vectors[text] = tuple(1.0 if i == index else 0.0 for i in range(3))
        clock.set(T0 + timedelta(hours=index))
        await service.remember(OWNER, text, source="auto_captured", category=text)
    assert [m.content for m in db.assistant_memories.list_active(OWNER)] == ["факт в", "факт б"]


@pytest.mark.asyncio
async def test_a_recalled_memory_outlives_an_older_unused_one(env) -> None:
    service, embedder, clock, settings, db = env
    settings.set("assistant_memory_max_transient", OWNER, "2")
    embedder.vectors.update({"а": (1, 0, 0), "б": (0, 1, 0), "в": (0, 0, 1)})
    old = await service.remember(OWNER, "а", source="auto_captured", category="a")
    clock.set(T0 + timedelta(hours=1))
    await service.remember(OWNER, "б", source="auto_captured", category="b")
    for _ in range(3):
        db.assistant_memories.touch_recalled(OWNER, [old.memory.id], clock.now())
    clock.set(T0 + timedelta(hours=2))
    await service.remember(OWNER, "в", source="auto_captured", category="c")
    assert {m.content for m in db.assistant_memories.list_active(OWNER)} == {"а", "в"}


@pytest.mark.asyncio
async def test_permanent_memories_are_never_evicted_and_do_not_count_against_the_cap(env) -> None:
    service, embedder, clock, settings, db = env
    settings.set("assistant_memory_max_transient", OWNER, "1")
    for index, text in enumerate(["п1", "п2", "п3"]):
        embedder.vectors[text] = tuple(1.0 if i == index else 0.0 for i in range(4))
        await service.remember(
            OWNER, text, source="user_confirmed", permanence="permanent", category=text
        )
    embedder.vectors["т"] = (0, 0, 0, 1)
    clock.set(T0 + timedelta(hours=1))
    await service.remember(OWNER, "т", source="auto_captured", category="т")
    assert db.assistant_memories.count_active(OWNER, permanence="permanent") == 3
    assert db.assistant_memories.count_active(OWNER, permanence="transient") == 1


# -- management and isolation -------------------------------------------------------------


@pytest.mark.asyncio
async def test_forget_deletes_the_row_for_real(env) -> None:
    service, embedder, _, _, db = env
    embedder.vectors["секретный факт"] = (1, 0, 0)
    stored = await service.remember(OWNER, "секретный факт", source="auto_captured")
    assert service.forget(OWNER, stored.memory.id) is True
    assert db.assistant_memories.get(OWNER, stored.memory.id) is None
    assert service.forget(OWNER, stored.memory.id) is False


@pytest.mark.asyncio
async def test_an_owner_never_sees_or_forgets_another_owners_memories(env) -> None:
    service, embedder, _, _, db = env
    embedder.vectors.update({"факт первого": (1, 0, 0), "запрос": (1, 0, 0)})
    mine = await service.remember(OWNER, "факт первого", source="auto_captured")
    assert service.list_memories(OTHER) == []
    assert service.get(OTHER, mine.memory.id) is None
    assert service.forget(OTHER, mine.memory.id) is False
    assert await service.recall(OTHER, "запрос") == []
    assert db.assistant_memories.get(OWNER, mine.memory.id) is not None


@pytest.mark.asyncio
async def test_a_retired_memory_is_hidden(env) -> None:
    service, embedder, clock, _, db = env
    embedder.vectors.update({"старый факт": (1, 0, 0), "запрос": (1, 0, 0)})
    stored = await service.remember(OWNER, "старый факт", source="auto_captured")
    assert db.assistant_memories.retire(OWNER, stored.memory.id, clock.now())
    assert service.get(OWNER, stored.memory.id) is None
    assert service.list_memories(OWNER) == []
    assert await service.recall(OWNER, "запрос") == []
