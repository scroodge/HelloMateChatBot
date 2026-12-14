"""Tests for per-contact durable facts extraction (Phase 11)."""

from __future__ import annotations

import json
import struct
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.db import Database
from app.services.contact_facts_service import (
    KNOWN_KEYS,
    ContactFactsService,
    _build_extraction_messages,
    _parse_facts_json,
)
from app.services.memory_service import MemoryService
from app.services.settings_service import SettingsService

OWNER_ID = 100000001
_ALLOWED = frozenset(KNOWN_KEYS)


def _make(tmp_path, *, interval=5, enabled=True, llm_return=None):
    db = Database(f"sqlite:///{tmp_path / 'facts.db'}")
    db.open()
    memory = MemoryService(db.memory, window_size=10)
    settings = SettingsService(db.settings, "ru", 9)
    llm = MagicMock()
    llm.complete = AsyncMock(return_value=json.dumps(llm_return or {}, ensure_ascii=False))
    svc = ContactFactsService(
        repository=db.facts,
        memory_service=memory,
        llm_service=llm,
        settings_service=settings,
        refresh_interval=interval,
        enabled=enabled,
    )
    return svc, memory, llm, db


def _pack_vec(values: list[float]) -> bytes:
    return struct.pack(f"{len(values)}f", *values)


class FakeEmbeddingService:
    """Deterministic vectors for the exact strings a WI-1.5 dedup test controls."""

    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self._vectors = vectors

    async def embed(self, text: str) -> bytes:
        return _pack_vec(self._vectors[text])


def _fill(memory: MemoryService, user_id: int, n: int) -> None:
    for i in range(n):
        if i % 2 == 0:
            memory.record_user_message(user_id, f"contact msg {i}")
        else:
            memory.record_assistant_message(user_id, f"owner msg {i}")


# ---------------------------------------------------------------------------
# _parse_facts_json unit tests
# ---------------------------------------------------------------------------


def test_parse_plain_json() -> None:
    raw = '{"name": "Саша", "city": "Москва"}'
    result = _parse_facts_json(raw, _ALLOWED)
    assert result == {"name": "Саша", "city": "Москва"}


def test_parse_fenced_json() -> None:
    raw = '```json\n{"name": "Ivan", "occupation": "дизайнер"}\n```'
    result = _parse_facts_json(raw, _ALLOWED)
    assert result == {"name": "Ivan", "occupation": "дизайнер"}


def test_parse_python_dict_from_local_model() -> None:
    raw = "{'name': 'Ольга', 'city': 'Минск'}"
    result = _parse_facts_json(raw, _ALLOWED)
    assert result == {"name": "Ольга", "city": "Минск"}


def test_parse_ignores_unknown_keys() -> None:
    raw = '{"name": "Петя", "secret_key": "oops", "city": "Минск"}'
    result = _parse_facts_json(raw, _ALLOWED)
    assert "secret_key" not in result
    assert result["name"] == "Петя"
    assert result["city"] == "Минск"


def test_parse_ignores_empty_values() -> None:
    raw = '{"name": "Ира", "city": ""}'
    result = _parse_facts_json(raw, _ALLOWED)
    assert "city" not in result


def test_parse_invalid_returns_empty() -> None:
    assert _parse_facts_json("not json at all", _ALLOWED) == {}
    assert _parse_facts_json("{}", _ALLOWED) == {}
    assert _parse_facts_json("[]", _ALLOWED) == {}
    assert _parse_facts_json("{{'name': 'Ольга'}}", _ALLOWED) == {}


def test_extraction_prompt_rejects_role_leakage_and_chat_noise() -> None:
    prompt = _build_extraction_messages(
        [
            {"role": "assistant", "content": "У меня есть сын Лёша"},
            {"role": "user", "content": "А у меня нет детей"},
            {"role": "user", "content": "Люблю иногда пошутить про мухоморы"},
        ],
        {"family": "сын Лёша"},
        "ru",
        multi_keys={"family", "interests"},
    )

    assert "верни пустой объект {}" in prompt[0]["content"]
    assert "{{}}" not in prompt[0]["content"]

    system = prompt[0]["content"]
    user = prompt[1]["content"]
    assert "никогда не приписывай Контакту факты из сообщений Я" in system
    assert "шутки, сарказм, вопросы" in system
    assert "не повторяй их без нового явного подтверждения" in system
    assert "Я: У меня есть сын Лёша" in user
    assert "Контакт: А у меня нет детей" in user


# ---------------------------------------------------------------------------
# Service integration tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_extraction_below_interval(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path, interval=5)
    with db:
        _fill(memory, 1, 4)  # 4 messages, interval=5 → skip
        await svc.maybe_extract(1)
        llm.complete.assert_not_called()
        assert svc.facts_as_dict(1) == {}


@pytest.mark.asyncio
async def test_extraction_fires_at_interval(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path, interval=5, llm_return={"name": "Дима", "city": "Брест"})
    with db:
        _fill(memory, 1, 5)  # exactly 5 → extract
        await svc.maybe_extract(1)
        llm.complete.assert_awaited_once()
        facts = svc.facts_as_dict(1)
        assert facts["name"] == "Дима"
        assert facts["city"] == "Брест"


@pytest.mark.asyncio
async def test_extraction_not_repeated_until_more_messages(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path, interval=5, llm_return={"name": "Аня"})
    with db:
        _fill(memory, 1, 5)
        await svc.maybe_extract(1)
        assert llm.complete.await_count == 1

        # call again without adding messages → should not re-extract
        await svc.maybe_extract(1)
        assert llm.complete.await_count == 1


@pytest.mark.asyncio
async def test_extraction_reruns_after_more_messages(tmp_path) -> None:
    svc, memory, llm, db = _make(
        tmp_path, interval=5, llm_return={"name": "Коля", "city": "Гомель"}
    )
    with db:
        _fill(memory, 1, 5)
        await svc.maybe_extract(1)
        assert llm.complete.await_count == 1

        # add 5 more
        _fill(memory, 1, 5)
        await svc.maybe_extract(1)
        assert llm.complete.await_count == 2


@pytest.mark.asyncio
async def test_facts_merged_not_replaced(tmp_path) -> None:
    """Existing facts survive across extractions; new run adds/updates."""
    db = Database(f"sqlite:///{tmp_path / 'facts.db'}")
    db.open()
    memory = MemoryService(db.memory, window_size=10)
    settings = SettingsService(db.settings, "ru", 9)

    call_count = 0
    returns = [
        {"name": "Света", "city": "Минск"},
        {"city": "Москва", "occupation": "юрист"},  # city updated, name not mentioned
    ]

    async def _complete(messages):
        nonlocal call_count
        r = returns[min(call_count, len(returns) - 1)]
        call_count += 1
        return json.dumps(r)

    llm = MagicMock()
    llm.complete = _complete

    svc = ContactFactsService(
        repository=db.facts,
        memory_service=memory,
        llm_service=llm,
        settings_service=settings,
        refresh_interval=3,
        enabled=True,
    )
    with db:
        _fill(memory, 1, 3)
        await svc.maybe_extract(1)
        assert svc.facts_as_dict(1)["name"] == "Света"
        assert svc.facts_as_dict(1)["city"] == "Минск"

        _fill(memory, 1, 3)
        await svc.maybe_extract(1)
        facts = svc.facts_as_dict(1)
        # name persists from first extraction
        assert facts["name"] == "Света"
        # city updated
        assert facts["city"] == "Москва"
        # new fact added
        assert facts["occupation"] == "юрист"


@pytest.mark.asyncio
async def test_disabled_does_nothing(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path, enabled=False)
    with db:
        _fill(memory, 1, 20)
        await svc.maybe_extract(1)
        llm.complete.assert_not_called()
        assert svc.facts_as_dict(1) == {}


@pytest.mark.asyncio
async def test_llm_error_does_not_raise(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path, interval=5)
    llm.complete = AsyncMock(side_effect=RuntimeError("LLM down"))
    with db:
        _fill(memory, 1, 5)
        await svc.maybe_extract(1)  # must not raise
        assert svc.facts_as_dict(1) == {}


@pytest.mark.asyncio
async def test_set_fact_validates_key(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path)
    with db:
        with pytest.raises(ValueError, match="Unknown fact key"):
            await svc.set_fact(1, "unknown_bad_key", "value")


@pytest.mark.asyncio
async def test_manual_set_and_delete(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "name", "Вася")
        await svc.set_fact(1, "city", "Гродно")
        assert svc.facts_as_dict(1) == {"name": "Вася", "city": "Гродно"}
        svc.delete_fact(1, "city")
        assert svc.facts_as_dict(1) == {"name": "Вася"}
        svc.clear_facts(1)
        assert svc.facts_as_dict(1) == {}


@pytest.mark.asyncio
async def test_replacing_fact_preserves_temporal_provenance(tmp_path) -> None:
    svc, _memory, _llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "city", "Минск")
        first = svc.get_facts(1)[0]

        await svc.set_fact(1, "city", "Гродно")
        current = svc.get_facts(1)[0]
        history = svc.fact_history(1, "city")

    assert current.value == "Гродно"
    assert current.owner_confirmed is True
    assert current.confidence == 1.0
    assert current.version_id and current.version_id != first.version_id
    assert len(history) == 1
    assert history[0]["value"] == "Минск"
    assert history[0]["valid_until"] is not None
    assert history[0]["superseded_by"] == current.version_id


@pytest.mark.asyncio
async def test_extracted_fact_records_latest_contact_message_as_source(tmp_path) -> None:
    svc, memory, _llm, db = _make(tmp_path, interval=1, llm_return={"city": "Минск"})
    with db:
        source = memory.record_user_message(1, "Я живу в Минске")
        await svc.maybe_extract(1)
        fact = svc.get_facts(1)[0]

    assert fact.source_message_id == source.id
    assert fact.confidence == 0.6
    assert fact.owner_confirmed is False


# ---------------------------------------------------------------------------
# Conflict protection (WI-1.5): an owner-confirmed single-valued fact is never
# silently overwritten by a conflicting, less-authoritative write.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_confirmed_fact_refuses_a_conflicting_auto_extraction(tmp_path) -> None:
    svc, _memory, _llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "city", "Минск", owner_confirmed=True, confidence=1.0)

        outcome = await svc.set_fact(1, "city", "Москва", owner_confirmed=False, confidence=0.6)

        assert outcome == "protected"
        assert svc.facts_as_dict(1)["city"] == "Минск"  # unchanged
        assert svc.fact_history(1, "city") == []  # nothing archived: nothing changed


@pytest.mark.asyncio
async def test_a_second_owner_confirmed_write_can_still_change_the_fact(tmp_path) -> None:
    svc, _memory, _llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "city", "Минск", owner_confirmed=True)
        outcome = await svc.set_fact(1, "city", "Москва", owner_confirmed=True)

        assert outcome == "stored"
        assert svc.facts_as_dict(1)["city"] == "Москва"


@pytest.mark.asyncio
async def test_an_auto_extraction_may_still_update_a_non_owner_confirmed_fact(tmp_path) -> None:
    svc, _memory, _llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "city", "Минск", owner_confirmed=False, confidence=0.6)
        outcome = await svc.set_fact(1, "city", "Москва", owner_confirmed=False, confidence=0.6)

        assert outcome == "stored"
        assert svc.facts_as_dict(1)["city"] == "Москва"


@pytest.mark.asyncio
async def test_reconfirming_the_same_value_is_never_protected(tmp_path) -> None:
    """Re-observing the identical value is a confirmation, not a conflict."""

    svc, _memory, _llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "city", "Минск", owner_confirmed=True, confidence=1.0)
        outcome = await svc.set_fact(1, "city", "Минск", owner_confirmed=False, confidence=0.6)

        assert outcome == "stored"
        assert svc.facts_as_dict(1)["city"] == "Минск"


@pytest.mark.asyncio
async def test_extraction_protects_an_owner_confirmed_fact_end_to_end(tmp_path) -> None:
    """The extraction pipeline itself never overwrites an owner-confirmed fact."""

    svc, memory, _llm, db = _make(tmp_path, interval=1, llm_return={"city": "Москва"})
    with db:
        await svc.set_fact(1, "city", "Минск", owner_confirmed=True)
        memory.record_user_message(1, "Кстати, я переехала")
        await svc.maybe_extract(1)

        assert svc.facts_as_dict(1)["city"] == "Минск"


@pytest.mark.asyncio
async def test_extraction_calls_on_protected_with_the_conflicting_values(tmp_path) -> None:
    """WI-1.5 fast-follow: a protected write is reported, not just silently dropped."""

    svc, memory, _llm, db = _make(tmp_path, interval=1, llm_return={"city": "Москва"})
    calls: list[tuple[int, str, str, str]] = []
    svc.on_protected = lambda user_id, key, existing, rejected: calls.append(
        (user_id, key, existing, rejected)
    )
    with db:
        await svc.set_fact(1, "city", "Минск", owner_confirmed=True)
        memory.record_user_message(1, "Кстати, я переехала")
        await svc.maybe_extract(1)

    assert calls == [(1, "city", "Минск", "Москва")]


@pytest.mark.asyncio
async def test_a_failing_on_protected_callback_never_breaks_extraction(tmp_path) -> None:
    svc, memory, _llm, db = _make(tmp_path, interval=1, llm_return={"city": "Москва"})
    svc.on_protected = MagicMock(side_effect=RuntimeError("proposals db down"))
    with db:
        await svc.set_fact(1, "city", "Минск", owner_confirmed=True)
        memory.record_user_message(1, "Кстати, я переехала")
        await svc.maybe_extract(1)  # must not raise

        assert svc.facts_as_dict(1)["city"] == "Минск"  # protection itself still applied
        assert db.facts.get_meta(1) is not None  # the watermark still advanced


# ---------------------------------------------------------------------------
# Multi-valued facts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_builtin_appends(tmp_path) -> None:
    """interests is a built-in multi key — set_fact appends, not overwrites."""
    svc, memory, llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "interests", "футбол")
        await svc.set_fact(1, "interests", "музыка")
        structured = svc.facts_structured(1)
        assert structured["interests"]["multi"] is True
        assert structured["interests"]["values"] == ["футбол", "музыка"]


@pytest.mark.asyncio
async def test_multi_dedup_case_insensitive(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "interests", "Футбол")
        await svc.set_fact(1, "interests", "футбол")
        assert svc.facts_structured(1)["interests"]["values"] == ["Футбол"]


@pytest.mark.asyncio
async def test_multi_comma_split(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "interests", "футбол, музыка, кино")
        assert svc.facts_structured(1)["interests"]["values"] == ["футбол", "музыка", "кино"]


@pytest.mark.asyncio
async def test_facts_as_dict_joins_multi(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "interests", "футбол")
        await svc.set_fact(1, "interests", "музыка")
        await svc.set_fact(1, "name", "Катя")
        flat = svc.facts_as_dict(1)
        assert flat["interests"] == "футбол, музыка"
        assert flat["name"] == "Катя"


@pytest.mark.asyncio
async def test_facts_structured_single(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "name", "Катя")
        s = svc.facts_structured(1)
        assert s["name"]["multi"] is False
        assert s["name"]["values"] == ["Катя"]
        assert s["name"]["label"] == "Имя"  # localized built-in label


@pytest.mark.asyncio
async def test_remove_fact_value(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "interests", "футбол, музыка, кино")
        svc.remove_fact_value(1, "interests", "музыка")
        assert svc.facts_structured(1)["interests"]["values"] == ["футбол", "кино"]


@pytest.mark.asyncio
async def test_remove_last_value_deletes_key(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "interests", "футбол")
        svc.remove_fact_value(1, "interests", "футбол")
        assert "interests" not in svc.facts_structured(1)


@pytest.mark.asyncio
async def test_multi_value_cap(tmp_path) -> None:
    from app.services.contact_facts_service import MAX_FACT_VALUES

    svc, memory, llm, db = _make(tmp_path)
    with db:
        for i in range(MAX_FACT_VALUES + 5):
            await svc.set_fact(1, "interests", f"item{i}")
        assert len(svc.facts_structured(1)["interests"]["values"]) == MAX_FACT_VALUES


# ---------------------------------------------------------------------------
# Multi-value semantic dedup (WI-1.5): beyond exact case-insensitive matching.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_value_dedup_catches_a_semantic_near_duplicate(tmp_path) -> None:
    """ "футбол" and "люблю футбол" are the same interest to an embedding model."""

    svc, memory, llm, db = _make(tmp_path)
    svc.embedding_service = FakeEmbeddingService(
        {"футбол": [1.0, 0.0], "люблю футбол": [0.99, 0.01]}
    )
    with db:
        await svc.set_fact(1, "interests", "футбол")
        outcome = await svc.set_fact(1, "interests", "люблю футбол")

        assert outcome == "duplicate"
        assert svc.facts_structured(1)["interests"]["values"] == ["футбол"]


@pytest.mark.asyncio
async def test_multi_value_dedup_keeps_a_genuinely_different_value(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path)
    svc.embedding_service = FakeEmbeddingService({"футбол": [1.0, 0.0], "музыка": [0.0, 1.0]})
    with db:
        await svc.set_fact(1, "interests", "футбол")
        outcome = await svc.set_fact(1, "interests", "музыка")

        assert outcome == "appended"
        assert svc.facts_structured(1)["interests"]["values"] == ["футбол", "музыка"]


@pytest.mark.asyncio
async def test_multi_value_dedup_catches_a_near_duplicate_among_several_new_values(
    tmp_path,
) -> None:
    """A candidate can also match one already accepted earlier in the same call."""

    svc, memory, llm, db = _make(tmp_path)
    svc.embedding_service = FakeEmbeddingService(
        {"футбол": [1.0, 0.0], "люблю футбол": [0.99, 0.01], "музыка": [0.0, 1.0]}
    )
    with db:
        outcome = await svc.set_fact(1, "interests", "футбол, люблю футбол, музыка")

        assert outcome == "appended"
        assert svc.facts_structured(1)["interests"]["values"] == ["футбол", "музыка"]


@pytest.mark.asyncio
async def test_multi_value_dedup_falls_back_to_exact_matching_on_embedding_failure(
    tmp_path,
) -> None:
    """A model outage never blocks a fact write (fail-open, as elsewhere in the codebase)."""

    svc, memory, llm, db = _make(tmp_path)
    broken = MagicMock()
    broken.embed = AsyncMock(side_effect=RuntimeError("model down"))
    svc.embedding_service = broken
    with db:
        await svc.set_fact(1, "interests", "футбол")
        outcome = await svc.set_fact(1, "interests", "музыка")

        assert outcome == "appended"
        assert svc.facts_structured(1)["interests"]["values"] == ["футбол", "музыка"]


@pytest.mark.asyncio
async def test_multi_value_dedup_without_an_embedding_service_is_exact_only(tmp_path) -> None:
    """Default construction: only exact case-insensitive dedup applies (unchanged behavior)."""

    svc, memory, llm, db = _make(tmp_path)
    assert svc.embedding_service is None
    with db:
        await svc.set_fact(1, "interests", "футбол")
        outcome = await svc.set_fact(1, "interests", "люблю футбол")  # not an exact match

        assert outcome == "appended"
        assert svc.facts_structured(1)["interests"]["values"] == ["футбол", "люблю футбол"]


@pytest.mark.asyncio
async def test_custom_multi_category(tmp_path) -> None:
    from app.services.fact_categories_service import FactCategoriesService

    db = Database(f"sqlite:///{tmp_path / 'facts.db'}")
    db.open()
    with db:
        cats = FactCategoriesService(db.fact_categories)
        fav_key = cats.add_category("Любимое", multi=True)
        memory = MemoryService(db.memory, window_size=10)
        settings = SettingsService(db.settings, "ru", 9)
        svc = ContactFactsService(
            repository=db.facts,
            memory_service=memory,
            llm_service=MagicMock(),
            settings_service=settings,
            refresh_interval=5,
            enabled=True,
            categories_service=cats,
        )
        await svc.set_fact(1, fav_key, "суши")
        await svc.set_fact(1, fav_key, "Матрица")
        assert svc.facts_structured(1)[fav_key]["values"] == ["суши", "Матрица"]


@pytest.mark.asyncio
async def test_facts_for_prompt_uses_labels(tmp_path) -> None:
    """The reply prompt must see human labels, not raw slugs."""
    from app.services.fact_categories_service import FactCategoriesService

    db = Database(f"sqlite:///{tmp_path / 'facts.db'}")
    db.open()
    with db:
        cats = FactCategoriesService(db.fact_categories)
        fav_key = cats.add_category("Любимая еда", multi=True)
        dislike_key = cats.add_category("Не нравится", multi=True)
        memory = MemoryService(db.memory, window_size=10)
        settings = SettingsService(db.settings, "ru", 9)
        svc = ContactFactsService(
            repository=db.facts,
            memory_service=memory,
            llm_service=MagicMock(),
            settings_service=settings,
            refresh_interval=5,
            enabled=True,
            categories_service=cats,
        )
        await svc.set_fact(1, "name", "Ирина")
        await svc.set_fact(1, fav_key, "безе")
        await svc.set_fact(1, dislike_key, "шоколадный торт, клубнику со сметаной")

        prompt_facts = svc.facts_for_prompt(1, "ru")
        # Built-in localized + custom labels, no raw slugs
        assert prompt_facts["Имя"] == "Ирина"
        assert prompt_facts["Любимая еда"] == "безе"
        assert prompt_facts["Не нравится"] == "шоколадный торт, клубнику со сметаной"
        assert fav_key not in prompt_facts
        assert dislike_key not in prompt_facts


@pytest.mark.asyncio
async def test_extraction_appends_multi(tmp_path) -> None:
    """Across extractions, a multi key accumulates rather than overwrites."""
    db = Database(f"sqlite:///{tmp_path / 'facts.db'}")
    db.open()
    memory = MemoryService(db.memory, window_size=10)
    settings = SettingsService(db.settings, "ru", 9)

    call_count = 0
    returns = [{"interests": "футбол"}, {"interests": "музыка"}]

    async def _complete(messages):
        nonlocal call_count
        r = returns[min(call_count, len(returns) - 1)]
        call_count += 1
        return json.dumps(r, ensure_ascii=False)

    llm = MagicMock()
    llm.complete = _complete

    svc = ContactFactsService(
        repository=db.facts,
        memory_service=memory,
        llm_service=llm,
        settings_service=settings,
        refresh_interval=3,
        enabled=True,
    )
    with db:
        _fill(memory, 1, 3)
        await svc.maybe_extract(1)
        _fill(memory, 1, 3)
        await svc.maybe_extract(1)
        assert svc.facts_structured(1)["interests"]["values"] == ["футбол", "музыка"]


@pytest.mark.asyncio
async def test_clear_facts_resets_extraction_watermark(tmp_path) -> None:
    svc, memory, llm, db = _make(tmp_path)
    with db:
        await svc.set_fact(1, "name", "Ошибочное имя")
        db.facts.set_meta(1, 100)

        svc.clear_facts(1)

        assert svc.facts_as_dict(1) == {}
        assert db.facts.get_meta(1) is None


@pytest.mark.asyncio
async def test_rebuild_reextracts_full_history_in_batches(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.services.contact_facts_service.REBUILD_BATCH_SIZE", 3)
    svc, memory, llm, db = _make(tmp_path, interval=2)
    llm.complete = AsyncMock(
        side_effect=[
            '{"name": "Ирина"}',
            '{"city": "Минск"}',
            '{"interests": "прогулки"}',
        ]
    )
    with db:
        _fill(memory, 1, 8)
        # Auto-extracted value, not an owner correction: the rebuild may replace it.
        await svc.set_fact(1, "name", "Имя неизвестно", owner_confirmed=False)
        db.facts.set_meta(1, 8)

        result = await svc.rebuild(1)

        assert llm.complete.await_count == 3
        assert result == {
            "name": "Ирина",
            "city": "Минск",
            "interests": "прогулки",
        }
        assert memory.count_messages(1) == 8
        assert db.facts.get_meta(1).last_message_count == 8
