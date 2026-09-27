"""Scheduled job for the assistant heartbeat (docs/assistant/ARCHITECTURE.md section 2, rule 5).

Anything that sends a Telegram message runs in the bot's event loop, so the heartbeat is a
``JobQueue`` job and not a ``BackgroundWorker`` handler. The job lives in memory: after a
restart the first tick runs 10 seconds after startup and catches up from the database.
"""

from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, ContextTypes

from app.services.assistant_actions import Button
from app.services.assistant_heartbeat_service import AssistantHeartbeatService
from app.services.assistant_retention_service import AssistantRetentionService

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 60
RETENTION_INTERVAL_SECONDS = 24 * 60 * 60


class TelegramNotifier:
    """Sends heartbeat messages through the running application's bot."""

    def __init__(self, application: Application) -> None:
        self._application = application

    async def send(self, owner_id: int, text: str, buttons: list[list[Button]]) -> None:
        markup = None
        if buttons:
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(label, callback_data=data) for label, data in row]
                    for row in buttons
                ]
            )
        await self._application.bot.send_message(chat_id=owner_id, text=text, reply_markup=markup)


async def assistant_heartbeat(context: ContextTypes.DEFAULT_TYPE) -> None:
    """One heartbeat tick. Errors are contained so the schedule keeps running."""

    service = context.bot_data.get("assistant_heartbeat_service")
    if not isinstance(service, AssistantHeartbeatService):
        logger.error("Assistant heartbeat service is not configured")
        return
    try:
        await service.tick()
    except Exception:
        logger.exception("Assistant heartbeat tick failed")


async def assistant_retention(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Once a day: prune the action log past its configured age (WI-3.10)."""

    service = context.bot_data.get("assistant_retention_service")
    if not isinstance(service, AssistantRetentionService):
        logger.error("Assistant retention service is not configured")
        return
    try:
        service.prune()
    except Exception:
        logger.exception("Assistant retention run failed")


def register_assistant_jobs(application: Application) -> None:
    """Register the 60-second heartbeat and the daily retention prune."""

    if application.job_queue is None:
        logger.warning("Job queue is unavailable; assistant reminders are disabled")
        return
    application.job_queue.run_repeating(
        assistant_heartbeat,
        interval=HEARTBEAT_INTERVAL_SECONDS,
        first=10,
        name="assistant_heartbeat",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 30},
    )
    application.job_queue.run_repeating(
        assistant_retention,
        interval=RETENTION_INTERVAL_SECONDS,
        first=60,
        name="assistant_retention",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 300},
    )
