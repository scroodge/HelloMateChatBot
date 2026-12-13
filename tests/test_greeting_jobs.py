"""Scheduled greetings must never write to a contact or consume a due date."""

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from app.config import Config
from app.database.db import Database
from app.handlers.incoming import handle_incoming_text
from app.jobs.greeting_jobs import send_scheduled_greetings
from app.main import build_application
from app.services.business_service import BusinessService
from app.services.contact_access import ContactAccess
from app.services.draft_service import DraftService
from app.services.greeting_rules_service import GreetingRulesService
from app.services.greeting_service import GreetingService
from app.services.memory_service import MemoryService
from app.services.processing_status_service import ProcessingStatusService
from app.services.reply_service import ReplyService
from app.services.settings_service import SettingsService
from tests.test_config_llm import base_env  # noqa: F401

CONTACT = 100000002
ZONE = ZoneInfo("UTC")


def test_application_does_not_schedule_contact_greetings(base_env) -> None:  # noqa: F811
    config = Config.from_env()
    with Database(config.database_url) as db:
        application = build_application(config, db)
        assert application.job_queue is not None
        assert not application.job_queue.get_jobs_by_name("scheduled_greetings")


@pytest.fixture(params=["default", "rule"])
def due_greeting(tmp_path, request):
    with Database(f"sqlite:///{tmp_path / 'greetings.db'}") as db:
        now = datetime.now(ZONE)
        settings = SettingsService(db.settings, default_language="ru", default_greeting_hour=9)
        settings.set_greeting_hour(CONTACT, now.hour)
        greetings = GreetingService(db.greetings, ZONE)
        rules = GreetingRulesService(db.greeting_rules)
        if request.param == "rule":
            rules.add_rule(CONTACT, "Hello", "daily", hour=now.hour)
            assert rules.get_due_rules(CONTACT, now)

        access = ContactAccess(db.contacts, {100000001})
        access.discover(CONTACT, "Test", "direct")
        access.decide(100000001, CONTACT, approve=True)
        yield SimpleNamespace(
            bot=SimpleNamespace(send_message=AsyncMock()),
            bot_data={
                "contact_access": access,
                "business_service": BusinessService(db.business),
                "settings_service": settings,
                "greeting_service": greetings,
                "greeting_rules_service": rules,
                "greeting_text": "Hello",
                "timezone": ZONE,
                "memory_service": MagicMock(spec=MemoryService),
            },
        )

        assert greetings.get_last_greeting_date(CONTACT) is None
        if request.param == "rule":
            assert rules.list_rules(CONTACT)[0].last_sent_date is None


@pytest.mark.asyncio
@pytest.mark.parametrize("business", [False, True], ids=["direct", "business"])
@pytest.mark.parametrize("mode", ["suggest", "off", "auto"])
async def test_due_greeting_stays_unsent(due_greeting, business, mode) -> None:
    data = due_greeting.bot_data
    settings = data["settings_service"]
    # Seed legacy auto directly because the mode setter rejects it.
    settings.save_user_settings(
        replace(settings.get_user_settings(CONTACT), business_reply_mode=mode)
    )
    if business:
        data["business_service"].save_chat(
            chat_id=CONTACT, contact_user_id=CONTACT, connection_id="test"
        )

    await send_scheduled_greetings(due_greeting)

    due_greeting.bot.send_message.assert_not_called()
    data["memory_service"].record_assistant_message.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["suggest", "off", "auto"])
async def test_incoming_message_cannot_trigger_due_greeting(due_greeting, mode) -> None:
    # Old queued events may carry raw auto even after settings have been normalized.
    replies = MagicMock(spec=ReplyService)
    replies.draft_reply = AsyncMock(return_value="Draft")
    inbox = MagicMock()
    status = ProcessingStatusService()
    due_greeting.bot_data.update(
        reply_service=replies,
        suggestions_service=inbox,
        processing_status_service=status,
        draft_service=DraftService(due_greeting.bot_data["contact_access"], status, inbox),
    )
    await handle_incoming_text(
        contact_user_id=CONTACT,
        message_text="Hi",
        context=due_greeting,
        reply_fn=due_greeting.bot.send_message,
        reply_mode=mode,
    )

    due_greeting.bot.send_message.assert_not_called()
    due_greeting.bot_data["memory_service"].record_assistant_message.assert_not_called()
    if mode == "off":
        replies.draft_reply.assert_not_called()
        inbox.record.assert_not_called()
    else:
        inbox.record.assert_called_once_with(CONTACT, "Hi", "Draft")
