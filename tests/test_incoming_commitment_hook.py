"""The commitment-extraction hook in the incoming pipeline (WI-3.8): off by default, guarded."""

from __future__ import annotations

from datetime import time
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from app.database.db import Database
from app.handlers.incoming import _maybe_schedule_commitment_extraction
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_service import AssistantTaskService
from app.services.commitment_extractor import CommitmentExtractor
from app.services.settings_service import SettingsService

OWNER = 100000001
CONTACT = 555000001


def _context(*, enabled: bool):
    db = Database("sqlite:///:memory:")
    db.open()
    settings_service = SettingsService(db.settings, "ru", 9)
    assistant_settings = AssistantSettings(settings_service)
    if enabled:
        assistant_settings.set("assistant_commitment_extraction_enabled", OWNER, "1")

    extractor = MagicMock(spec=CommitmentExtractor)
    task_service = MagicMock(spec=AssistantTaskService)
    task_service.owner_zone = MagicMock(return_value=ZoneInfo("Europe/Minsk"))
    proposals_service = MagicMock()

    context = MagicMock()
    context.bot_data = {
        "commitment_extractor": extractor,
        "assistant_settings": assistant_settings,
        "learning_proposals_service": proposals_service,
        "assistant_task_service": task_service,
    }
    return context, extractor, assistant_settings


def test_off_by_default_never_schedules() -> None:
    context, extractor, _ = _context(enabled=False)

    _maybe_schedule_commitment_extraction(
        context,
        owner_id=OWNER,
        contact_user_id=CONTACT,
        contact_display_name="Анна",
        text="я перезвоню завтра",
    )

    extractor.schedule_proposal.assert_not_called()


def test_enabled_schedules_with_the_owners_zone_and_default_time() -> None:
    context, extractor, assistant_settings = _context(enabled=True)

    _maybe_schedule_commitment_extraction(
        context,
        owner_id=OWNER,
        contact_user_id=CONTACT,
        contact_display_name="Анна",
        text="я перезвоню завтра",
    )

    extractor.schedule_proposal.assert_called_once()
    kwargs = extractor.schedule_proposal.call_args.kwargs
    assert kwargs["owner_id"] == OWNER
    assert kwargs["contact_user_id"] == CONTACT
    assert kwargs["contact_display_name"] == "Анна"
    assert kwargs["text"] == "я перезвоню завтра"
    assert kwargs["zone"] == ZoneInfo("Europe/Minsk")
    assert kwargs["default_time"] == time(9, 0)
    assert kwargs["proposals_service"] is context.bot_data["learning_proposals_service"]


@pytest.mark.parametrize(
    "missing_key",
    [
        "commitment_extractor",
        "assistant_settings",
        "learning_proposals_service",
        "assistant_task_service",
    ],
)
def test_a_missing_dependency_never_schedules_and_never_raises(missing_key) -> None:
    context, extractor, _ = _context(enabled=True)
    context.bot_data.pop(missing_key)

    _maybe_schedule_commitment_extraction(
        context,
        owner_id=OWNER,
        contact_user_id=CONTACT,
        contact_display_name="Анна",
        text="я перезвоню завтра",
    )  # must not raise

    extractor.schedule_proposal.assert_not_called()
