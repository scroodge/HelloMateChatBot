"""Owner-facing gift analysis routes in the admin API."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.admin_routes import create_admin_router
from app.database.db import Database
from app.services.contact_access import ContactAccess
from app.services.gift_advisor_service import GiftAdvisorService
from app.services.greeting_rules_service import GreetingRulesService
from app.services.greeting_service import GreetingService
from app.services.memory_service import MemoryService
from app.services.mood_service import MoodService
from app.services.persona_service import PersonaService
from app.services.profile_service import ProfileService
from app.services.reply_service import ReplyService
from app.services.settings_service import SettingsService

ADMIN_ID = 100000001
CONTACT_ID = 100000002


class FakeLLM:
    async def complete(self, messages: list[dict[str, str]], **kwargs: object) -> str:
        return "{}"


def _client(db: Database) -> tuple[TestClient, ContactAccess, GiftAdvisorService]:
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
    gift_advisor_service = GiftAdvisorService(
        repository=db.gift_analyses,
        memory_service=memory_service,
        llm_service=FakeLLM(),
        jobs=db.background_jobs,
        contacts=contacts,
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
            gift_advisor_service=gift_advisor_service,
            mini_app_dev=True,
            dev_user_id=ADMIN_ID,
        ),
        prefix="/api",
    )
    return TestClient(app), contacts, gift_advisor_service


def test_gift_endpoints_require_approved_contact(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-api-denied.db'}") as db:
        client, contacts, _ = _client(db)
        contacts.discover(100000003, "Не подтверждён", "test")

        response = client.get("/api/admin/users/100000003/gift-ideas")

    assert response.status_code == 403


def test_start_returns_queued_payload(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-api-start.db'}") as db:
        client, _, _ = _client(db)
        MemoryService(db.memory, 20).record_user_message(CONTACT_ID, "Хочу рюкзак")

        response = client.post(f"/api/admin/users/{CONTACT_ID}/gift-ideas")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "queued"
    assert payload["message_count"] == 1
    assert payload["stale"] is False


def test_ready_analysis_is_marked_stale_after_new_messages(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-api-stale.db'}") as db:
        client, _, gift = _client(db)
        memory = MemoryService(db.memory, 20)
        message = memory.record_user_message(CONTACT_ID, "Люблю керамику")
        gift.start(CONTACT_ID)
        db.gift_analyses.complete(
            CONTACT_ID,
            {
                "summary": "Любит керамику",
                "wishes": [],
                "interests": [],
                "constraints": [],
                "ideas": [],
                "missing": [],
            },
            message_count=1,
            source_message_max_id=int(message.id),
        )

        before = client.get(f"/api/admin/users/{CONTACT_ID}/gift-ideas").json()
        memory.record_assistant_message(CONTACT_ID, "Черновик бота")
        after_draft = client.get(f"/api/admin/users/{CONTACT_ID}/gift-ideas").json()
        memory.record_user_message(CONTACT_ID, "Новое сообщение")
        after = client.get(f"/api/admin/users/{CONTACT_ID}/gift-ideas").json()

    assert before["status"] == "ready"
    assert before["stale"] is False
    assert after_draft["stale"] is False
    assert after["stale"] is True


def test_delete_clears_cached_analysis(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-api-clear.db'}") as db:
        client, _, gift = _client(db)
        MemoryService(db.memory, 20).record_user_message(CONTACT_ID, "Хочу рюкзак")
        gift.start(CONTACT_ID)

        response = client.delete(f"/api/admin/users/{CONTACT_ID}/gift-ideas")
        state = client.get(f"/api/admin/users/{CONTACT_ID}/gift-ideas").json()
        assert db.gift_analyses.get(CONTACT_ID) is None

    assert response.status_code == 200
    assert state["status"] == "none"


def test_clearing_history_also_clears_gift_analysis(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'gift-api-history.db'}") as db:
        client, _, gift = _client(db)
        memory = MemoryService(db.memory, 20)
        memory.record_user_message(CONTACT_ID, "Хочу рюкзак")
        gift.start(CONTACT_ID)
        db.gift_analyses.complete(
            CONTACT_ID,
            {
                "summary": "Рюкзак",
                "wishes": [],
                "interests": [],
                "constraints": [],
                "ideas": [],
                "missing": [],
            },
            message_count=1,
            source_message_max_id=1,
        )

        response = client.delete(f"/api/admin/users/{CONTACT_ID}/messages")
        state = client.get(f"/api/admin/users/{CONTACT_ID}/gift-ideas").json()

    assert response.status_code == 200
    assert state["status"] == "none"


def test_delete_contact_removes_the_contact_and_their_data(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'contact-delete.db'}") as db:
        client, _, gift = _client(db)
        memory = MemoryService(db.memory, 20)
        memory.record_user_message(CONTACT_ID, "Хочу рюкзак")
        gift.start(CONTACT_ID)
        db.gift_analyses.complete(
            CONTACT_ID,
            {
                "summary": "Рюкзак",
                "wishes": [],
                "interests": [],
                "constraints": [],
                "ideas": [],
                "missing": [],
            },
            message_count=1,
            source_message_max_id=1,
        )

        response = client.delete(f"/api/admin/users/{CONTACT_ID}/contact")

        assert response.status_code == 200
        assert response.json() == {"deleted": True}
        assert memory.count_messages(CONTACT_ID) == 0
        assert db.gift_analyses.get(CONTACT_ID) is None
        assert db.contacts.approval(CONTACT_ID) is None
        assert client.get("/api/admin/users").json() == []
        assert client.get(f"/api/admin/users/{CONTACT_ID}").status_code == 404
        assert client.get("/api/admin/discovered-chats").json() == []


def test_delete_contact_is_owner_only(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'contact-delete-denied.db'}") as db:
        client, _, _ = _client(db)
        response = client.delete("/api/admin/users/100000003/contact")
    assert response.status_code == 404


def test_revoke_keeps_the_history_that_delete_removes(tmp_path: Path) -> None:
    with Database(f"sqlite:///{tmp_path / 'contact-revoke-keeps.db'}") as db:
        client, _, _ = _client(db)
        memory = MemoryService(db.memory, 20)
        memory.record_user_message(CONTACT_ID, "Люблю керамику")

        client.delete(f"/api/admin/users/{CONTACT_ID}/approval")

        assert memory.count_messages(CONTACT_ID) == 1
        discovered = client.get("/api/admin/discovered-chats").json()
        assert [row["user_id"] for row in discovered] == [CONTACT_ID]
