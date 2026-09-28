"""Typed per-owner assistant settings and the injectable clock.

Settings live in the existing ``bot_settings`` key/value table under ``<key>:<owner_id>``
(the same scheme as ``assistant_active:<owner_id>``). Defaults are in code; a stored value
that cannot be parsed falls back to the default and is logged once.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, time
from typing import Protocol

from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

DEFAULTS: dict[str, str] = {
    "assistant_heartbeat_enabled": "1",
    "assistant_quiet_hours": "22:00-08:00",
    "assistant_followup_interval_min": "30",
    "assistant_followup_max_attempts": "3",
    "assistant_daily_notification_cap": "20",
    "assistant_backoff_factor": "2",
    "assistant_pause_after_ignored": "3",
    "assistant_default_time": "09:00",
    "assistant_digest_time": "20:00",
    "assistant_task_triggers_enabled": "1",
    "assistant_task_extraction_enabled": "1",
    "assistant_commitment_extraction_enabled": "0",  # WI-3.8; off by default per the spec
    "assistant_memory_capture_enabled": "1",  # owner decision 2026-09-27: ON from the start
    "assistant_memory_notify": "1",  # show a "🧠 Запомнил" note with a forget button
    "assistant_memory_max_transient": "500",
    "assistant_paused_until": "",
    "assistant_auto_paused": "0",
    "assistant_blocked": "0",
    "assistant_quiet_hours_allow_due": "0",
    "assistant_last_deferral": "",
    "assistant_ignored_streak": "0",
    "assistant_last_digest_date": "",
    "assistant_last_probe": "",  # when a send to a blocked owner was last attempted
}


class Clock(Protocol):
    """Source of "now". Services take a clock in their constructor so tests can fix time."""

    def now(self) -> datetime:
        """Return the current time as an aware UTC datetime."""


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def parse_hhmm(text: str) -> time:
    """Parse ``HH:MM`` (24 h). Raises ``ValueError`` for anything else."""

    hours, minutes = text.strip().split(":")
    return time(int(hours), int(minutes))


class AssistantSettings:
    """Defensive accessor over ``bot_settings`` for one assistant owner at a time."""

    def __init__(self, settings_service: SettingsService) -> None:
        self._settings = settings_service
        self._warned: set[tuple[str, str]] = set()

    @staticmethod
    def _storage_key(key: str, owner_id: int) -> str:
        return f"{key}:{owner_id}"

    def get_str(self, key: str, owner_id: int) -> str:
        default = DEFAULTS[key]
        return self._settings.get_bot_setting(self._storage_key(key, owner_id), default)

    def set(self, key: str, owner_id: int, value: str) -> None:
        if key not in DEFAULTS:
            raise KeyError(key)
        self._settings.set_bot_setting(self._storage_key(key, owner_id), value)

    def get_int(self, key: str, owner_id: int, *, minimum: int = 0) -> int:
        raw = self.get_str(key, owner_id)
        try:
            value = int(raw)
            if value < minimum:
                raise ValueError("below minimum")
            return value
        except ValueError:
            self._warn(key, raw)
            return int(DEFAULTS[key])

    def get_bool(self, key: str, owner_id: int) -> bool:
        raw = self.get_str(key, owner_id).strip()
        if raw in ("0", "1"):
            return raw == "1"
        self._warn(key, raw)
        return DEFAULTS[key] == "1"

    def get_time(self, key: str, owner_id: int) -> time:
        raw = self.get_str(key, owner_id)
        try:
            return parse_hhmm(raw)
        except ValueError:
            self._warn(key, raw)
            return parse_hhmm(DEFAULTS[key])

    def get_time_range(self, key: str, owner_id: int) -> tuple[time, time] | None:
        """Parse ``HH:MM-HH:MM``. An empty value means "off" (None); invalid means the default."""

        raw = self.get_str(key, owner_id).strip()
        if not raw:
            return None
        try:
            start, end = raw.split("-")
            return parse_hhmm(start), parse_hhmm(end)
        except ValueError:
            self._warn(key, raw)
            start, end = DEFAULTS[key].split("-")
            return parse_hhmm(start), parse_hhmm(end)

    def _warn(self, key: str, raw: str) -> None:
        if (key, raw) not in self._warned:
            self._warned.add((key, raw))
            logger.warning("Invalid assistant setting %s=%r; using the default", key, raw)
