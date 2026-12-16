"""Gift analysis: transcript selection, structured parsing and grant handling."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.database.db import Database
from app.services.contact_access import ContactAccess
from app.services.gift_advisor_service import (
    GIFT_MAX_OUTPUT_TOKENS,
    SIGNAL_MAX_OUTPUT_TOKENS,
    GiftAdvisorService,
    merge_signals,
    parse_gift_result,
    parse_signals,
)
from app.services.memory_service import MemoryService

ADMIN_ID = 100000001
CONTACT_ID = 100000002


class FakeLLM:
    def __init__(self, reply: str, signals: str | None = None) -> None:
        self.reply = reply
        self.signals = signals or (
            '{"wishes": [], "interests": [], "constraints": [], "notes": []}'
        )
        self.calls: list[tuple[list[dict[str, str]], dict[str, object]]] = []

    async def complete(self, messages: list[dict[str, str]], **kwargs: object) -> str:
        self.calls.append((messages, kwargs))
        if kwargs.get("max_tokens") == SIGNAL_MAX_OUTPUT_TOKENS:
            return self.signals
        return self.reply

    def synthesis_calls(
        self,
    ) -> list[tuple[list[dict[str, str]], dict[str, object]]]:
        return [call for call in self.calls if call[1].get("max_tokens") == GIFT_MAX_OUTPUT_TOKENS]

    def signal_calls(self) -> list[tuple[list[dict[str, str]], dict[str, object]]]:
        return [
            call for call in self.calls if call[1].get("max_tokens") == SIGNAL_MAX_OUTPUT_TOKENS
        ]


def _approved_contact(db: Database) -> ContactAccess:
    contacts = ContactAccess(db.contacts, {ADMIN_ID})
    contacts.discover(CONTACT_ID, "Аня", "test")
    assert contacts.decide(ADMIN_ID, CONTACT_ID, approve=True)
    return contacts


def _service(db: Database, llm: object, **overrides: object) -> GiftAdvisorService:
    return GiftAdvisorService(
        repository=db.gift_analyses,
        memory_service=MemoryService(db.memory, 20),
        llm_service=llm,
        jobs=db.background_jobs,
        contacts=_approved_contact(db),
        **overrides,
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

        prompt = llm.synthesis_calls()[0][0]
        assert "AI draft should be ignored" not in prompt[1]["content"]
        assert "Последние сообщения" in prompt[1]["content"]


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

        synthesis = llm.synthesis_calls()
        assert len(synthesis) == 1
        _, kwargs = synthesis[0]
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


@pytest.mark.asyncio
async def test_every_chunk_of_a_long_history_is_read(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-chunks.db'}") as db:
        memory = MemoryService(db.memory, 20)
        first = memory.record_user_message(CONTACT_ID, "Я мечтаю о настоящем телескопе")
        for index in range(40):
            memory.record_user_message(CONTACT_ID, f"Обычная болтовня номер {index} про погоду")
        # Small chunks force several extraction calls over one history.
        signals = json.dumps(
            {
                "wishes": [{"text": "телескоп", "message_id": int(first.id)}],
                "interests": ["астрономия"],
                "constraints": [],
                "notes": [],
            },
            ensure_ascii=False,
        )
        llm = FakeLLM(_json_reply(int(first.id)), signals=signals)
        service = _service(db, llm, chunk_chars=200, recent_messages=5)

        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)

        saved = db.gift_analyses.get(CONTACT_ID)
        assert saved is not None
        assert saved.status == "ready"
        assert len(llm.signal_calls()) > 1
        # The oldest message still reaches the model and its citation is kept.
        assert int(first.id) in {e["message_id"] for e in saved.result["wishes"][0]["evidence"]}
        synthesis_prompt = llm.synthesis_calls()[0][0][1]["content"]
        assert "Выжимка по всей переписке" in synthesis_prompt
        assert "телескоп" in synthesis_prompt
        coverage = saved.result["coverage"]
        assert coverage["analyzed_messages"] == 41
        assert coverage["total_messages"] == 41
        assert coverage["truncated"] is False


def test_parse_signals_drops_ids_that_are_not_stored() -> None:
    class Message:
        id = 7
        content = "Хочу настольную игру"
        authored_by = "contact"
        role = "user"

        class created_at:  # noqa: N801 - stand-in for a datetime
            @staticmethod
            def date() -> object:
                class Day:
                    @staticmethod
                    def isoformat() -> str:
                        return "2026-12-01"

                return Day()

    class Owner:
        id = 9
        content = "Подарю что-нибудь"
        authored_by = "owner"
        role = "user"
        created_at = Message.created_at

    by_id = {7: Message(), 9: Owner()}
    raw = json.dumps(
        {
            "wishes": [
                {"text": "настольная игра", "message_id": 7},
                {"text": "телескоп", "message_id": 99},
            ],
            "interests": ["настолки", "настолки"],
            "constraints": [],
            "notes": [{"text": "скоро день рождения", "message_id": 9}],
        },
        ensure_ascii=False,
    )

    parsed = parse_signals(raw, by_id)

    assert [w["text"] for w in parsed["wishes"]] == ["настольная игра"]
    assert parsed["wishes"][0]["created_at"] == "2026-12-01"
    assert [i["text"] for i in parsed["interests"]] == ["настолки"]
    assert parsed["notes"][0]["message_id"] == 9


def test_merge_signals_deduplicates_and_keeps_order() -> None:
    merged = merge_signals(
        [
            {
                "wishes": [{"text": "Рюкзак", "message_id": 1, "created_at": "2026-12-01"}],
                "interests": [{"text": "походы"}],
                "constraints": [{"text": "аллергия на орехи"}],
                "notes": [],
            },
            {
                "wishes": [
                    {"text": "рюкзак", "message_id": 1, "created_at": "2026-12-01"},
                    {"text": "Рюкзак", "message_id": 2, "created_at": "2026-12-05"},
                ],
                "interests": [{"text": "Походы"}],
                "constraints": [],
                "notes": [{"text": "любит горы", "message_id": 2, "created_at": "2026-12-05"}],
            },
        ]
    )

    # Newest signals win the capped list.
    assert [w["message_id"] for w in merged["wishes"]] == [2, 1]
    assert len(merged["interests"]) == 1
    assert len(merged["constraints"]) == 1
    assert merged["notes"][0]["text"] == "любит горы"


@pytest.mark.asyncio
async def test_all_failed_chunks_report_a_failure(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-chunks-fail.db'}") as db:
        memory = MemoryService(db.memory, 20)
        memory.record_user_message(CONTACT_ID, "Люблю керамику")
        llm = FakeLLM(_json_reply(1), signals="это не JSON")
        service = _service(db, llm)

        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)

        saved = db.gift_analyses.get(CONTACT_ID)
        assert saved is not None
        assert saved.status == "failed"
        assert "разобрать переписку" in (saved.error or "")
        assert llm.synthesis_calls() == []


def test_wishes_only_keep_the_contact_words() -> None:
    class Message:
        def __init__(self, message_id: int, author: str) -> None:
            self.id = message_id
            self.content = "Хочу фонарик"
            self.authored_by = author
            self.role = "user"

        class created_at:  # noqa: N801 - stand-in for a datetime
            @staticmethod
            def date() -> object:
                class Day:
                    @staticmethod
                    def isoformat() -> str:
                        return "2026-07-27"

                return Day()

    by_id = {1: Message(1, "owner"), 2: Message(2, "contact")}
    raw = json.dumps(
        {
            "summary": "Тест",
            "wishes": [
                {"text": "фонарик", "evidence": [{"message_id": 1, "quote": "x"}]},
                {"text": "фонарик", "evidence": [{"message_id": 2, "quote": "x"}]},
            ],
            "ideas": [],
        },
        ensure_ascii=False,
    )

    result = parse_gift_result(raw, by_id)
    assert [w["evidence"][0]["message_id"] for w in result["wishes"]] == [2]

    signals = parse_signals(
        json.dumps(
            {"wishes": [{"text": "фонарик", "message_id": 1}], "notes": []}, ensure_ascii=False
        ),
        by_id,
    )
    assert signals["wishes"] == []


@pytest.mark.asyncio
async def test_a_cut_off_answer_is_retried_once_with_a_shorter_ask(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-retry.db'}") as db:
        memory = MemoryService(db.memory, 20)
        message = memory.record_user_message(CONTACT_ID, "Хочу рюкзак для походов")

        class RetryLLM:
            def __init__(self) -> None:
                self.synthesis: list[list[dict[str, str]]] = []

            async def complete(self, messages: list[dict[str, str]], **kwargs: object) -> str:
                if kwargs.get("max_tokens") == SIGNAL_MAX_OUTPUT_TOKENS:
                    return '{"wishes": [], "interests": [], "constraints": [], "notes": []}'
                self.synthesis.append(messages)
                if len(self.synthesis) == 1:
                    return '{"summary": "обрыв", "ideas": [{"title": "рюкзак"'
                return _json_reply(int(message.id))

        llm = RetryLLM()
        service = _service(db, llm)

        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)

        saved = db.gift_analyses.get(CONTACT_ID)
        assert saved is not None
        assert saved.status == "ready"
        assert len(llm.synthesis) == 2
        assert "короче" in llm.synthesis[1][-1]["content"]


def test_repairs_the_json_mistakes_local_models_make() -> None:
    from app.services.gift_advisor_service import _extract_object

    data = _extract_object(
        '{"wishes": [{"text": "Фонарик", "message_id": 12345"}], "notes": [{"text": "a",'
        ' "message_id": 1,},], }'
    )
    assert data["wishes"][0]["message_id"] == 12345
    assert data["notes"][0]["text"] == "a"


@pytest.mark.asyncio
async def test_second_run_only_reads_new_messages(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-incremental.db'}") as db:
        memory = MemoryService(db.memory, 20)
        first = memory.record_user_message(CONTACT_ID, "Я мечтаю о телескопе")
        llm = FakeLLM(
            _json_reply(int(first.id)),
            signals=json.dumps(
                {"wishes": [{"text": "телескоп", "message_id": int(first.id)}], "notes": []},
                ensure_ascii=False,
            ),
        )
        service = _service(db, llm)

        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)
        assert len(llm.signal_calls()) == 1

        # Nothing new: no extraction at all, and the analysis is still ready.
        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)
        assert len(llm.signal_calls()) == 1

        second = memory.record_user_message(CONTACT_ID, "Ещё хочу звёздный атлас")
        llm.signals = json.dumps(
            {"wishes": [{"text": "звёздный атлас", "message_id": int(second.id)}], "notes": []},
            ensure_ascii=False,
        )
        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)

        assert len(llm.signal_calls()) == 2
        only_new = llm.signal_calls()[-1][0][1]["content"]
        assert "звёздный атлас" in only_new
        assert "телескопе" not in only_new

        saved = db.gift_analyses.get(CONTACT_ID)
        assert saved is not None
        assert saved.status == "ready"
        # Signals from both runs are merged and the watermark moved forward.
        assert int(saved.signals_max_id) == int(second.id)
        assert saved.signals is not None
        assert {w["text"] for w in saved.signals["wishes"]} == {"телескоп", "звёздный атлас"}
        assert saved.result["coverage"]["new_messages"] == 1
        assert saved.result["coverage"]["total_messages"] == 2


@pytest.mark.asyncio
async def test_signals_survive_a_failed_synthesis(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-signals-kept.db'}") as db:
        memory = MemoryService(db.memory, 20)
        message = memory.record_user_message(CONTACT_ID, "Хочу рюкзак")
        llm = FakeLLM(
            "не JSON",
            signals=json.dumps(
                {"wishes": [{"text": "рюкзак", "message_id": int(message.id)}], "notes": []},
                ensure_ascii=False,
            ),
        )
        service = _service(db, llm)

        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)

        saved = db.gift_analyses.get(CONTACT_ID)
        assert saved is not None
        assert saved.status == "failed"
        assert saved.signals is not None
        assert saved.signals["wishes"][0]["text"] == "рюкзак"
        assert int(saved.signals_max_id) == int(message.id)


@pytest.mark.asyncio
async def test_partial_extraction_retries_without_new_messages(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-retry.db'}") as db:
        memory = MemoryService(db.memory, 20)
        first = memory.record_user_message(CONTACT_ID, "Хочу телескоп")
        second = memory.record_user_message(CONTACT_ID, "Хочу атлас")

        class FailsOnce(FakeLLM):
            can_fail = True

            async def complete(self, messages, **kwargs):
                if kwargs.get("max_tokens") == SIGNAL_MAX_OUTPUT_TOKENS:
                    is_second = "Хочу атлас" in messages[1]["content"]
                    self.calls.append((messages, kwargs))
                    if is_second and self.can_fail:
                        self.can_fail = False
                        raise RuntimeError("synthetic transient failure")
                    item = second if is_second else first
                    return json.dumps({"wishes": [{"text": item.content, "message_id": item.id}]})
                return await super().complete(messages, **kwargs)

        llm = FailsOnce(_json_reply(int(first.id)))
        service = _service(db, llm, chunk_chars=30)
        for expected_calls, successful, failed in [(2, 1, 1), (4, 2, 0), (4, 2, 0)]:
            service.start(CONTACT_ID)
            await service.run(CONTACT_ID)
            saved = db.gift_analyses.get(CONTACT_ID)
            assert saved is not None and saved.status == "ready"
            assert len(llm.signal_calls()) == expected_calls
            assert saved.result["coverage"]["analyzed_messages"] == successful
            assert saved.result["coverage"]["failed_chunks"] == failed
        assert {w["text"] for w in saved.signals["wishes"]} == {first.content, second.content}


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_kind", ["loader", "chunks"])
async def test_limited_history_stays_partial_on_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit_kind: str
) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-window.db'}") as db:
        memory = MemoryService(db.memory, 20)
        messages = [
            memory.record_user_message(CONTACT_ID, f"Хочу подарок номер {i}") for i in range(3)
        ]
        if limit_kind == "loader":
            monkeypatch.setattr("app.services.gift_advisor_service.PAGE_SIZE", 2)
            # One page already reaches the character budget, but fits into extraction.
            service_opts = {"chunk_chars": 60, "max_chunks": 2}
            expected = 2
        else:
            service_opts = {"chunk_chars": 30, "max_chunks": 1}
            expected = 1
        llm = FakeLLM(_json_reply(int(messages[-1].id)))
        service = _service(db, llm, **service_opts)
        calls = None
        for _ in range(2):
            service.start(CONTACT_ID)
            await service.run(CONTACT_ID)
            saved = db.gift_analyses.get(CONTACT_ID)
            assert saved is not None and saved.status == "ready"
            assert saved.result["coverage"]["truncated"] is True
            assert saved.result["coverage"]["analyzed_messages"] == expected
            if calls is None:
                calls = len(llm.signal_calls())
            else:
                assert len(llm.signal_calls()) == calls

        # A wider window can load old rows, but those rows were never extracted.
        wider = _service(db, llm, chunk_chars=200, max_chunks=4)
        wider.start(CONTACT_ID)
        await wider.run(CONTACT_ID)
        saved = db.gift_analyses.get(CONTACT_ID)
        assert saved is not None
        assert saved.result["coverage"]["total_messages"] == 3
        assert saved.result["coverage"]["truncated"] is True
        assert saved.result["coverage"]["analyzed_messages"] == expected
        assert len(llm.signal_calls()) == calls


@pytest.mark.asyncio
async def test_legacy_cursor_is_rebuilt_once(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-legacy.db'}") as db:
        memory = MemoryService(db.memory, 20)
        latest = memory.record_user_message(CONTACT_ID, "Хочу атлас")
        llm = FakeLLM(_json_reply(int(latest.id)))
        service = _service(db, llm)
        service.start(CONTACT_ID)
        db.gift_analyses.store_signals(CONTACT_ID, {"wishes": []}, signals_max_id=int(latest.id))
        await service.run(CONTACT_ID)
        service.start(CONTACT_ID)
        await service.run(CONTACT_ID)
        assert len(llm.signal_calls()) == 1
