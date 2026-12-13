"""Gift analysis: transcript selection, structured parsing and grant handling."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.database.db import Database
from app.services.contact_access import ContactAccess
from app.services.gift_advisor_service import (
    GIFT_MAX_OUTPUT_TOKENS,
    GiftAdvisorService,
    parse_gift_result,
)
from app.services.memory_service import MemoryService

ADMIN_ID = 100000001
CONTACT_ID = 100000002


class FakeLLM:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[tuple[list[dict[str, str]], dict[str, object]]] = []

    async def complete(self, messages: list[dict[str, str]], **kwargs: object) -> str:
        self.calls.append((messages, kwargs))
        return self.reply


def _approved_contact(db: Database) -> ContactAccess:
    contacts = ContactAccess(db.contacts, {ADMIN_ID})
    contacts.discover(CONTACT_ID, "Аня", "test")
    assert contacts.decide(ADMIN_ID, CONTACT_ID, approve=True)
    return contacts


def _service(db: Database, llm: object) -> GiftAdvisorService:
    return GiftAdvisorService(
        repository=db.gift_analyses,
        memory_service=MemoryService(db.memory, 20),
        llm_service=llm,
        jobs=db.background_jobs,
        contacts=_approved_contact(db),
    )


def _json_reply(message_id: int) -> str:
    payload = {
        "summary": "Аня любит походы и просила рюкзак.",
        "wishes": [
            {
                "text": "Рюкзак",
                "evidence": [{"message_id": message_id, "quote": "выдуманная цитата"}],
            }
        ],
        "interests": ["походы"],
        "constraints": ["аллергия на орехи"],
        "ideas": [
            {
                "title": "Туристический рюкзак",
                "why": "просила сама",
                "price_range": "5000–8000 ₽",
                "confidence": "high",
                "risk": "размер",
                "evidence": [{"message_id": message_id, "quote": "хочу рюкзак"}],
            }
        ],
        "missing": ["размер спины"],
    }
    return "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"


@pytest.mark.asyncio
async def test_analysis_uses_stored_quotes_and_ignores_bot_drafts(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift.db'}") as db:
        memory = MemoryService(db.memory, 20)
        user_message = memory.record_user_message(CONTACT_ID, "Хочу рюкзак для походов")
        memory.record_assistant_message(CONTACT_ID, "AI draft should be ignored")
        second = memory.record_user_message(CONTACT_ID, "У меня аллергия на орехи")
        llm = FakeLLM(_json_reply(int(user_message.id)))
        service = _service(db, llm)

        row = service.start(CONTACT_ID)
        assert row.status == "queued"
        await service.run(CONTACT_ID)

        saved = db.gift_analyses.get(CONTACT_ID)
        assert saved is not None
        assert saved.status == "ready"
        assert saved.message_count == 2
        assert saved.source_message_max_id == int(second.id)
        assert saved.result["ideas"][0]["title"] == "Туристический рюкзак"
        # Quotes come from the database, never from the model.
        assert saved.result["ideas"][0]["evidence"][0]["quote"] == "Хочу рюкзак для походов"
        assert saved.result["wishes"][0]["evidence"][0]["quote"] == "Хочу рюкзак для походов"

        prompt = llm.calls[0][0]
        assert "AI draft should be ignored" not in prompt[1]["content"]
        assert prompt[1]["content"].startswith("Переписка")


@pytest.mark.asyncio
async def test_second_start_does_not_queue_a_duplicate_job(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-dup.db'}") as db:
        memory = MemoryService(db.memory, 20)
        memory.record_user_message(CONTACT_ID, "Люблю керамику")
        service = _service(db, FakeLLM(_json_reply(1)))

        first = service.start(CONTACT_ID)
        second = service.start(CONTACT_ID)

        assert first.updated_at == second.updated_at
        assert db.background_jobs.stats()["pending"] == 1


@pytest.mark.asyncio
async def test_invalid_model_output_fails_without_leaking_text(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-invalid.db'}") as db:
        memory = MemoryService(db.memory, 20)
        memory.record_user_message(CONTACT_ID, "Секретная деталь подарка")
        service = _service(db, FakeLLM("это не JSON"))

        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)

        saved = db.gift_analyses.get(CONTACT_ID)
        assert saved is not None
        assert saved.status == "failed"
        assert saved.result is None
        assert "Секретная деталь" not in (saved.error or "")


@pytest.mark.asyncio
async def test_revoked_grant_stops_queued_analysis(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-revoke.db'}") as db:
        memory = MemoryService(db.memory, 20)
        memory.record_user_message(CONTACT_ID, "Хочу что-нибудь тёплое")
        contacts = _approved_contact(db)
        llm = FakeLLM(_json_reply(1))
        service = GiftAdvisorService(
            repository=db.gift_analyses,
            memory_service=memory,
            llm_service=llm,
            jobs=db.background_jobs,
            contacts=contacts,
        )

        service.start(CONTACT_ID)
        contacts.decide(ADMIN_ID, CONTACT_ID, approve=False)
        await service.run(CONTACT_ID)

        saved = db.gift_analyses.get(CONTACT_ID)
        assert saved is not None
        assert saved.status == "failed"
        assert "отозван" in (saved.error or "")
        assert llm.calls == []


@pytest.mark.asyncio
async def test_only_bot_messages_are_not_analyzed(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-bot.db'}") as db:
        memory = MemoryService(db.memory, 20)
        memory.record_assistant_message(CONTACT_ID, "Черновик бота")
        llm = FakeLLM(_json_reply(1))
        service = _service(db, llm)

        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)

        saved = db.gift_analyses.get(CONTACT_ID)
        assert saved is not None
        assert saved.status == "failed"
        assert llm.calls == []


def test_start_requires_messages(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-empty.db'}") as db:
        service = _service(db, FakeLLM("{}"))
        with pytest.raises(ValueError):
            service.start(CONTACT_ID)


def test_parse_drops_ideas_without_valid_evidence() -> None:
    with pytest.raises(ValueError):
        parse_gift_result(
            '{"summary": "", "ideas": [{"title": "Без источника", "evidence": []}]}', {}
        )


def test_parse_accepts_fenced_json_without_newline() -> None:
    result = parse_gift_result('```json{"summary": "Любит кофе"}```', {})
    assert result["summary"] == "Любит кофе"
    assert result["ideas"] == []


@pytest.mark.asyncio
async def test_analysis_allows_a_larger_output_budget_than_a_reply(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-budget.db'}") as db:
        memory = MemoryService(db.memory, 20)
        message = memory.record_user_message(CONTACT_ID, "Хочу рюкзак для походов")
        llm = FakeLLM(_json_reply(int(message.id)))
        service = _service(db, llm)

        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)

        _, kwargs = llm.calls[0]
        assert kwargs["purpose"] == "gift"
        assert kwargs["max_tokens"] == GIFT_MAX_OUTPUT_TOKENS
        assert GIFT_MAX_OUTPUT_TOKENS > 512


@pytest.mark.asyncio
async def test_truncated_response_is_reported_as_a_length_limit(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-truncated.db'}") as db:
        memory = MemoryService(db.memory, 20)
        memory.record_user_message(CONTACT_ID, "Люблю керамику")
        truncated = (
            '{"summary": "Любит керамику", "wishes": [{"text": "Кружка", '
            '"evidence": [{"message_id": 1, "quote": "керамику"'
        )
        service = _service(db, FakeLLM(truncated))

        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)

        saved = db.gift_analyses.get(CONTACT_ID)
        assert saved is not None
        assert saved.status == "failed"
        assert "лимит длины" in (saved.error or "")
        assert "формате" not in (saved.error or "")
