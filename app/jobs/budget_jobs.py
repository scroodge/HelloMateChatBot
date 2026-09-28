"""Scheduled job for the per-pillar cloud budget guard (WI-2.3).

Once a day, each pillar's monthly cloud token usage is checked against its configured budget
(if any). The first time a pillar crosses its budget in a given month, every admin is sent one
notice; ``BudgetGuardService.check_and_get_first_crossing`` itself guarantees "once per month
per pillar", so this job stays a plain daily tick with no de-duplication logic of its own.
"""

from __future__ import annotations

import logging

from telegram.ext import Application, ContextTypes

from app.i18n import translate
from app.services.budget_guard_service import PILLARS, BudgetGuardService
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

BUDGET_CHECK_INTERVAL_SECONDS = 24 * 60 * 60


async def check_budget(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Once a day: notify the owner(s) the first time a pillar crosses its monthly budget."""

    service = context.bot_data.get("budget_guard_service")
    settings_service = context.bot_data.get("settings_service")
    if not isinstance(service, BudgetGuardService) or not isinstance(
        settings_service, SettingsService
    ):
        logger.error("Budget guard service is not configured")
        return
    admin_user_ids = context.bot_data.get("admin_user_ids") or set()
    try:
        for pillar in PILLARS:
            usage = service.check_and_get_first_crossing(pillar)
            if usage is None:
                continue
            for admin_id in admin_user_ids:
                lang = settings_service.get_language(admin_id)
                pillar_name = translate(f"budget.pillar.{pillar}", lang)
                text = translate(
                    "budget.over_notice",
                    lang,
                    pillar=pillar_name,
                    tokens=usage.total_tokens,
                    budget=usage.budget_tokens,
                )
                await context.bot.send_message(chat_id=admin_id, text=text)
    except Exception:
        logger.exception("Budget guard check failed")


def register_budget_jobs(application: Application) -> None:
    """Register the daily budget-crossing check."""

    if application.job_queue is None:
        logger.warning("Job queue is unavailable; the budget guard check is disabled")
        return
    application.job_queue.run_repeating(
        check_budget,
        interval=BUDGET_CHECK_INTERVAL_SECONDS,
        first=120,
        name="budget_check",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 300},
    )
