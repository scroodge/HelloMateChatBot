"""Pause, resume and the ignored-notification streak (WI-3.11).

All state is per owner, in ``bot_settings`` through ``AssistantSettings``:
``assistant_paused_until`` (UTC text, set by ``/pause``), ``assistant_auto_paused`` (set when
the owner keeps ignoring follow-ups) and ``assistant_ignored_streak``. The heartbeat executor
only *reads* the pause flags; this service is what changes them.

The streak counts confirmed follow-up messages (attempt 2 or later) since the owner last
interacted. Any task command or button resets it and clears the auto-pause. The follow-up
interval grows with the streak (see ``ActionExecutor``). When the streak reaches
``assistant_pause_after_ignored`` the assistant pauses itself and sends one message.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.database.util import parse_utc_iso, utc_iso
from app.i18n import translate
from app.services.assistant_actions import Notifier
from app.services.assistant_settings import AssistantSettings, Clock, SystemClock
from app.services.assistant_task_service import AssistantTaskService
from app.services.assistant_time_grammar import local_to_utc
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

MAX_PAUSE = timedelta(days=30)
_DURATION = re.compile(r"^(\d+)\s*([mhd])$", re.IGNORECASE)
_UNTIL = re.compile(r"^until\s+(\d{1,2}):(\d{2})$", re.IGNORECASE)
_UNIT = {"m": timedelta(minutes=1), "h": timedelta(hours=1), "d": timedelta(days=1)}


def parse_pause(text: str, now: datetime, zone: ZoneInfo) -> datetime | None:
    """Parse ``<N>m|<N>h|<N>d`` or ``until HH:MM`` into a UTC end time; None if invalid.

    A time that has already passed today means tomorrow. Zero, negative and longer than 30
    days are invalid.
    """

    text = text.strip()
    if match := _DURATION.match(text):
        span = int(match.group(1)) * _UNIT[match.group(2).lower()]
        return now + span if timedelta(0) < span <= MAX_PAUSE else None
    if match := _UNTIL.match(text):
        hours, minutes = int(match.group(1)), int(match.group(2))
        if hours > 23 or minutes > 59:
            return None
        local = now.astimezone(zone)
        end = local_to_utc(local.date(), time(hours, minutes), zone)
        if end <= now:
            end = local_to_utc(local.date() + timedelta(days=1), time(hours, minutes), zone)
        return end if end - now <= MAX_PAUSE else None
    return None


class AssistantPauseService:
    def __init__(
        self,
        *,
        settings: AssistantSettings,
        settings_service: SettingsService,
        tasks: AssistantTaskService,
        notifier: Notifier | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.settings = settings
        self.settings_service = settings_service
        self.tasks = tasks
        self.notifier = notifier
        self.clock = clock or SystemClock()

    # -- commands --------------------------------------------------------------------------

    def pause(self, owner_id: int, text: str) -> datetime | None:
        """Pause until the time described by ``text``. None when it cannot be parsed."""

        until = parse_pause(text, self.clock.now(), self.tasks.owner_zone(owner_id))
        if until is None:
            return None
        self.settings.set("assistant_paused_until", owner_id, utc_iso(until))
        return until

    def resume(self, owner_id: int) -> None:
        """Clear both pauses and the streak."""

        self.settings.set("assistant_paused_until", owner_id, "")
        self.reset(owner_id)

    def paused_until(self, owner_id: int) -> datetime | None:
        """The end of a manual pause, if one is active."""

        raw = self.settings.get_str("assistant_paused_until", owner_id).strip()
        if not raw:
            return None
        try:
            until = parse_utc_iso(raw)
        except ValueError:
            return None
        return until if until > self.clock.now() else None

    def auto_paused(self, owner_id: int) -> bool:
        return self.settings.get_bool("assistant_auto_paused", owner_id)

    # -- ignored streak --------------------------------------------------------------------

    def reset(self, owner_id: int) -> None:
        """The owner interacted: streak back to 0 and the auto-pause is lifted."""

        if self.settings.get_int("assistant_ignored_streak", owner_id) != 0:
            self.settings.set("assistant_ignored_streak", owner_id, "0")
        if self.auto_paused(owner_id):
            self.settings.set("assistant_auto_paused", owner_id, "0")

    def register_followup(self, owner_id: int) -> bool:
        """Count one confirmed follow-up. True when this one triggered the auto-pause."""

        streak = self.settings.get_int("assistant_ignored_streak", owner_id) + 1
        self.settings.set("assistant_ignored_streak", owner_id, str(streak))
        limit = self.settings.get_int("assistant_pause_after_ignored", owner_id, minimum=1)
        if streak >= limit and not self.auto_paused(owner_id):
            self.settings.set("assistant_auto_paused", owner_id, "1")
            return True
        return False

    async def on_followup_sent(self, owner_id: int) -> None:
        """Executor hook: count the follow-up and announce the auto-pause once."""

        if not self.register_followup(owner_id) or self.notifier is None:
            return
        lang = self.settings_service.get_language(owner_id)
        try:
            await self.notifier.send(owner_id, translate("assistant.task.auto_paused", lang), [])
        except Exception:  # the pause itself is already stored; the notice is best effort
            logger.exception("Could not send the auto-pause notice")
