"""Freshness of the derived memory: durable dates, bounded retries, no data loss."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.admin_routes import create_admin_router
from app.database.db import Database
from app.services.contact_access import ContactAccess
from app.services.contact_facts_service import ContactFactsService
from app.services.greeting_rules_service import GreetingRulesService
from app.services.greeting_service import GreetingService
from app.services.memory_health_service import MemoryHealthService
from app.models.memory import ConversationSummary
from app.services.memory_service import MemoryService
from app.services.mood_service import MoodService
from app.services.persona_service import PersonaService
from app.services.profile_service import ProfileService
from app.services.reply_service import ReplyService
from app.services.settings_service import SettingsService
from app.services.summary_service import SummaryService

ADMIN_ID = 100000001
CONTACT_ID = 100000002


def _health(db: Database, **kwargs: int) -> MemoryHealthService:
    return MemoryHealthService(db.memory_refresh, **kwargs)


def _summary(tmp_path: Path, db: Database, health: MemoryHealthService, *, window: int = 5):
    memory = MemoryService(db.memory, window_size=window)
    llm = MagicMock()
    llm.complete = AsyncMock(return_value="СВОДКА")
    service = SummaryService(
        memory_service=memory,
        llm_service=llm,
        settings_service=SettingsService(db.settings, "ru", 9),
        window_size=window,
        refresh_interval=3,
        max_chars=1500,
        enabled=True,
        health=health,
    )
    return service, memory, llm


def _facts(db: Database, health: MemoryHealthService):
    memory = MemoryService(db.memory, window_size=10)
    llm = MagicMock()
    llm.complete = AsyncMock(return_value=json.dumps({"city": "Минск"}, ensure_ascii=False))
    service = ContactFactsService(
        repository=db.facts,
        memory_service=memory,
        llm_service=llm,
        settings_service=SettingsService(db.settings, "ru", 9),
        refresh_interval=2,
        enabled=True,
        health=health,
    )
    return service, memory, llm


def _fill(memory: MemoryService, user_id: int, count: int) -> None:
    for i in range(count):
        if i % 2 == 0:
            memory.record_user_message(user_id, f"contact {i}")
        else:
            memory.record_assistant_message(user_id, f"owner {i}")


def test_failure_backs_off_then_success_resets(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'health.db'}") as db:
        health = _health(db, backoff_base_seconds=60, backoff_max_seconds=3600)
        now = datetime.now().astimezone()

        health.record_success(CONTACT_ID, now=now)
        assert health.can_attempt(CONTACT_ID, now=now)

        state = health.record_failure(CONTACT_ID, "provider down", now=now)
        assert state.failed_attempts == 1
        assert state.last_status == "failed"
        assert state.retry_after == now + timedelta(seconds=60)
        # The date of the last good refresh survives the failure.
        assert state.last_success_at == now
        assert not health.can_attempt(CONTACT_ID, now=now)
        assert not health.can_attempt(CONTACT_ID, now=now + timedelta(seconds=30))
        assert health.can_attempt(CONTACT_ID, now=now + timedelta(seconds=61))

        second = health.record_failure(CONTACT_ID, "provider down", now=now + timedelta(minutes=2))
        assert second.failed_attempts == 2
        assert second.retry_after == now + timedelta(minutes=2, seconds=120)

        health.record_success(CONTACT_ID, now=now + timedelta(minutes=5))
        recovered = health.state(CONTACT_ID)
        assert recovered is not None
        assert recovered.last_status == "ok"
        assert recovered.failed_attempts == 0
        assert recovered.retry_after is None


def test_summary_backoff_is_capped(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'health-cap.db'}") as db:
        health = _health(db, backoff_base_seconds=60, backoff_max_seconds=600)
        assert [health.retry_delay_seconds(n) for n in range(1, 7)] == [
            60,
            120,
            240,
            480,
            600,
            600,
        ]


@pytest.mark.asyncio
async def test_rebuild_failure_keeps_previous_summary_and_its_date(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'summary-keep.db'}") as db:
        health = _health(db)
        service, memory, llm = _summary(tmp_path, db, health)
        _fill(memory, CONTACT_ID, 8)
        memory.set_summary(CONTACT_ID, "Прошлая удачная сводка", covered_count=3)
        previous = memory.get_summary(CONTACT_ID)
        assert previous is not None
        llm.complete = AsyncMock(side_effect=RuntimeError("provider down"))

        with pytest.raises(RuntimeError):
            await service.rebuild(CONTACT_ID)

        kept = memory.get_summary(CONTACT_ID)
        assert kept is not None
        assert kept.summary == "Прошлая удачная сводка"
        assert kept.covered_count == 3
        assert kept.updated_at == previous.updated_at
        assert memory.count_messages(CONTACT_ID) == 8

        state = health.state(CONTACT_ID)
        assert state is not None
        assert state.last_status == "failed"
        assert state.failed_attempts == 1
        assert "provider down" in (state.last_error or "")


@pytest.mark.asyncio
async def test_automatic_refresh_waits_out_the_backoff(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'summary-backoff.db'}") as db:
        health = _health(db, backoff_base_seconds=60)
        service, memory, llm = _summary(tmp_path, db, health)
        _fill(memory, CONTACT_ID, 8)
        llm.complete = AsyncMock(side_effect=RuntimeError("provider down"))
        await service.maybe_refresh(CONTACT_ID)
        assert llm.complete.await_count == 1
        assert memory.get_summary(CONTACT_ID) is None

        # Further messages must not hammer the provider again.
        _fill(memory, CONTACT_ID, 2)
        await service.maybe_refresh(CONTACT_ID)
        assert llm.complete.await_count == 1

        # Once the window passes, the next message retries and succeeds.
        llm.complete.side_effect = None
        llm.complete.return_value = "Свежая сводка"
        health.repository.record_failure(
            CONTACT_ID,
            at=datetime.now().astimezone() - timedelta(hours=1),
            error="provider down",
            failed_attempts=1,
            retry_after=datetime.now().astimezone() - timedelta(seconds=1),
        )
        _fill(memory, CONTACT_ID, 2)
        await service.maybe_refresh(CONTACT_ID)

        assert llm.complete.await_count == 2
        assert memory.get_summary(CONTACT_ID) is not None
        state = health.state(CONTACT_ID)
        assert state is not None and state.last_status == "ok"


@pytest.mark.asyncio
async def test_facts_rebuild_failure_keeps_existing_facts(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'facts-keep.db'}") as db:
        health = _health(db)
        service, memory, llm = _facts(db, health)
        _fill(memory, CONTACT_ID, 6)
        await service.set_fact(CONTACT_ID, "name", "Ирина")
        llm.complete = AsyncMock(side_effect=RuntimeError("provider down"))

        with pytest.raises(RuntimeError):
            await service.rebuild(CONTACT_ID)

        assert service.facts_as_dict(CONTACT_ID) == {"name": "Ирина"}
        state = health.state(CONTACT_ID)
        assert state is not None and state.last_status == "failed"


@pytest.mark.asyncio
async def test_facts_rebuild_keeps_owner_confirmed_values(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'facts-owner.db'}") as db:
        health = _health(db)
        service, memory, _ = _facts(db, health)
        _fill(memory, CONTACT_ID, 4)
        await service.set_fact(CONTACT_ID, "city", "Гомель")

        result = await service.rebuild(CONTACT_ID)

        assert result["city"] == "Гомель"
        assert result.get("name") is None


def _client(db: Database, health: MemoryHealthService) -> TestClient:
    contacts = ContactAccess(db.contacts, {ADMIN_ID})
    contacts.discover(CONTACT_ID, "Аня", "test")
    contacts.decide(ADMIN_ID, CONTACT_ID, approve=True)

    profile_service = ProfileService(db.profiles, "Europe/Minsk")
    mood_service = MoodService(db.moods)
    memory_service = MemoryService(db.memory, 20)
    settings_service = SettingsService(db.settings, "ru", 9)
    persona_service = PersonaService(
        settings_service=settings_service, owner_name="Way", bot_name="HelloMate"
    )
    reply_service = ReplyService(
        llm_service=None,
        memory_service=memory_service,
        mood_service=mood_service,
        profile_service=profile_service,
        settings_service=settings_service,
        enabled=False,
    )

    app = FastAPI()
    app.include_router(
        create_admin_router(
            contacts=contacts,
            bot_token="123:ABC",
            admin_user_ids={ADMIN_ID},
            profile_service=profile_service,
            mood_service=mood_service,
            memory_service=memory_service,
            settings_service=settings_service,
            persona_service=persona_service,
            reply_service=reply_service,
            greeting_service=GreetingService(db.greetings, None),
            greeting_rules_service=GreetingRulesService(db.greeting_rules),
            memory_health_service=health,
            mini_app_dev=True,
            dev_user_id=ADMIN_ID,
        ),
        prefix="/api",
    )
    return TestClient(app)


def test_contact_payload_reports_memory_freshness(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'memory-api.db'}") as db:
        health = _health(db)
        client = _client(db, health)
        memory = MemoryService(db.memory, 20)
        memory.record_user_message(CONTACT_ID, "Люблю керамику")
        moment = datetime.now().astimezone()
        health.record_success(CONTACT_ID, now=moment)
        db.memory.set_summary(
            ConversationSummary(
                user_id=CONTACT_ID,
                summary="Любит керамику",
                updated_at=moment,
                covered_count=1,
            )
        )

        payload = client.get(f"/api/admin/users/{CONTACT_ID}").json()["memory"]

    assert payload["last_success_at"] == moment.isoformat()
    assert payload["status"] == "ok"
    assert payload["stale"] is False
    assert payload["pending_summary_messages"] == 0


def test_contact_payload_marks_failed_memory_as_stale(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'memory-api-failed.db'}") as db:
        health = _health(db)
        client = _client(db, health)
        memory = MemoryService(db.memory, 20)
        memory.record_user_message(CONTACT_ID, "Люблю керамику")
        health.record_success(CONTACT_ID, now=datetime.now().astimezone())
        health.record_failure(CONTACT_ID, "provider down")

        payload = client.get(f"/api/admin/users/{CONTACT_ID}").json()["memory"]

    assert payload["status"] == "failed"
    assert payload["stale"] is True
    assert payload["error"] == "provider down"
    assert payload["failed_attempts"] == 1
    assert payload["retry_after"] is not None
    assert payload["last_success_at"] is not None


def test_rebuild_status_survives_a_restart(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'memory-api-idle.db'}") as db:
        health = _health(db)
        client = _client(db, health)
        memory = MemoryService(db.memory, 20)
        memory.record_user_message(CONTACT_ID, "Люблю керамику")
        health.record_failure(CONTACT_ID, "provider down")

        status = client.get(f"/api/admin/users/{CONTACT_ID}/memory/rebuild").json()

    assert status["status"] == "idle"
    assert status["memory"]["status"] == "failed"
    assert status["memory"]["failed_attempts"] == 1


def test_delete_contact_removes_memory_health(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'memory-delete.db'}") as db:
        health = _health(db)
        client = _client(db, health)
        MemoryService(db.memory, 20).record_user_message(CONTACT_ID, "Люблю керамику")
        health.record_failure(CONTACT_ID, "provider down")

        assert client.delete(f"/api/admin/users/{CONTACT_ID}/contact").status_code == 200

        assert health.state(CONTACT_ID) is None


def test_clear_history_forgets_the_memory_health(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'memory-clear.db'}") as db:
        health = _health(db)
        client = _client(db, health)
        MemoryService(db.memory, 20).record_user_message(CONTACT_ID, "Люблю керамику")
        health.record_success(CONTACT_ID, now=datetime.now().astimezone())

        assert client.delete(f"/api/admin/users/{CONTACT_ID}/messages").status_code == 200

        # The summary is gone, so its freshness date must go too.
        assert health.state(CONTACT_ID) is None
        assert db.contacts.approval(CONTACT_ID) is not None
