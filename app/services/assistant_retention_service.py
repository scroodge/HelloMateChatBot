"""Retention for the assistant action log (WI-3.10): prune entries past a configurable age.

Global, not per-owner: an operational housekeeping policy, not something one owner tunes for
themselves, so it lives in the plain global ``bot_settings`` key/value store rather than
``AssistantSettings``. Task-run pruning ("finished task runs" in the original plan) waits for
WI-3.12, which does not exist yet — there is nothing of that kind to prune today.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from app.services.assistant_settings import Clock, SystemClock
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

RETENTION_DAYS_SETTING = "assistant_action_log_retention_days"
DEFAULT_RETENTION_DAYS = 90


class AssistantRetentionService:
    def __init__(
        self,
        *,
        action_log: Any,
        settings_service: SettingsService,
        clock: Clock | None = None,
    ) -> None:
        self.action_log = action_log
        self.settings_service = settings_service
        self.clock = clock or SystemClock()

    @property
    def retention_days(self) -> int:
        raw = self.settings_service.get_bot_setting(
            RETENTION_DAYS_SETTING, str(DEFAULT_RETENTION_DAYS)
        )
        try:
            days = int(raw)
        except ValueError:
            days = DEFAULT_RETENTION_DAYS
        return days if days > 0 else DEFAULT_RETENTION_DAYS

    def prune(self) -> int:
        """Delete action-log entries older than the configured age. Returns the count removed."""

        cutoff = self.clock.now() - timedelta(days=self.retention_days)
        deleted = self.action_log.delete_older_than(cutoff)
        if deleted:
            logger.info(
                "Assistant retention: pruned %d action log entr%s older than %d days",
                deleted,
                "y" if deleted == 1 else "ies",
                self.retention_days,
            )
        return deleted
