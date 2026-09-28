"""The daily budget-guard check job (WI-2.3): registration and the notify-once behavior."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.db import Database
from app.jobs import budget_jobs
from app.services.budget_guard_service import BUDGET_SETTING, BudgetGuardService
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock

OWNER = 100000001
SECOND = 100000002
NOW = datetime(2026, 9, 15, 12, 0, tzinfo=UTC)


def _registered_call(application, func):
    for call in application.job_queue.run_repeating.call_args_list:
        if call.args == (func,):
            return call
    raise AssertionError(f"{func} was never registered")


def test_the_budget_check_is_registered_once_a_day() -> None:
    application = MagicMock()
    budget_jobs.register_budget_jobs(application)
    call = _registered_call(application, budget_jobs.check_budget)
    assert call.kwargs["interval"] == 24 * 60 * 60
    assert call.kwargs["job_kwargs"]["max_instances"] == 1


def test_registration_survives_a_missing_job_queue() -> None:
    application = MagicMock()
    application.job_queue = None
    budget_jobs.register_budget_jobs(application)  # only logs a warning


@pytest.fixture()
def env(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'budget_job.db'}") as db:
        settings_service = SettingsService(db.settings, "ru", 9)
        clock = FakeClock(NOW)
        service = BudgetGuardService(
            feedback_repository=db.feedback, settings_service=settings_service, clock=clock
        )
        context = MagicMock()
        context.bot_data = {
            "budget_guard_service": service,
            "settings_service": settings_service,
            "admin_user_ids": {OWNER, SECOND},
        }
        context.bot.send_message = AsyncMock()
        yield context, service, settings_service, db


def _seed_over_budget(db, settings_service, clock) -> None:
    settings_service.set_bot_setting(BUDGET_SETTING["contacts"], "10")
    db.feedback.add_generation_run(
        {
            "trace_id": "t1",
            "user_id": 555000001,
            "suggestion_id": None,
            "purpose": "reply",
            "provider": "openai",
            "model": "gpt",
            "prompt_version": "v1",
            "context_policy_version": "v1",
            "response_id": None,
            "input_tokens": 20,
            "output_tokens": 0,
            "cached_tokens": None,
            "latency_ms": 100,
            "finish_reason": "stop",
            "error_code": None,
            "fallback_chain": None,
            "created_at": clock.now().isoformat(),
        }
    )


@pytest.mark.asyncio
async def test_crossing_the_budget_notifies_every_admin(env) -> None:
    context, service, settings_service, db = env
    _seed_over_budget(db, settings_service, service.clock)

    await budget_jobs.check_budget(context)

    assert context.bot.send_message.await_count == 2
    recipients = {call.kwargs["chat_id"] for call in context.bot.send_message.await_args_list}
    assert recipients == {OWNER, SECOND}
    assert "контакты" in context.bot.send_message.await_args_list[0].kwargs["text"]


@pytest.mark.asyncio
async def test_under_budget_sends_nothing(env) -> None:
    context, service, settings_service, db = env
    settings_service.set_bot_setting(BUDGET_SETTING["contacts"], "1000")

    await budget_jobs.check_budget(context)

    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_second_run_the_same_month_does_not_re_notify(env) -> None:
    context, service, settings_service, db = env
    _seed_over_budget(db, settings_service, service.clock)

    await budget_jobs.check_budget(context)
    context.bot.send_message.reset_mock()
    await budget_jobs.check_budget(context)

    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_missing_service_logs_and_never_raises() -> None:
    context = MagicMock()
    context.bot_data = {}
    await budget_jobs.check_budget(context)  # must not raise
    context.bot.send_message.assert_not_called()
