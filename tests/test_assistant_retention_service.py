"""Assistant action-log retention (WI-3.10): a configurable age, pruned once a day."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.database.db import Database
from app.services.assistant_retention_service import (
    DEFAULT_RETENTION_DAYS,
    RETENTION_DAYS_SETTING,
    AssistantRetentionService,
)
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock

OWNER = 100000001
NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


@pytest.fixture()
def env(tmp_path):
    with Database(f"sqlite:///{tmp_path / 'retention.db'}") as db:
        settings_service = SettingsService(db.settings, "ru", 9)
        clock = FakeClock(NOW)
        service = AssistantRetentionService(
            action_log=db.assistant_action_log,
            settings_service=settings_service,
            clock=clock,
            task_runs=db.assistant_task_runs,
        )
        yield service, settings_service, clock, db


def add_entry(db, *, owner_id: int, now: datetime) -> None:
    db.assistant_action_log.add(
        owner_id=owner_id,
        run_id="run-1",
        kind="task",
        action_type="send",
        outcome="executed",
        now=now,
    )


def test_the_default_retention_is_90_days(env) -> None:
    service, *_ = env
    assert service.retention_days == DEFAULT_RETENTION_DAYS == 90


def test_retention_days_is_configurable(env) -> None:
    service, settings_service, _, _ = env
    settings_service.set_bot_setting(RETENTION_DAYS_SETTING, "30")
    assert service.retention_days == 30


@pytest.mark.parametrize("bad", ["not a number", "0", "-5"])
def test_an_invalid_or_non_positive_setting_falls_back_to_the_default(env, bad) -> None:
    service, settings_service, _, _ = env
    settings_service.set_bot_setting(RETENTION_DAYS_SETTING, bad)
    assert service.retention_days == DEFAULT_RETENTION_DAYS


def test_prune_removes_only_entries_older_than_the_cutoff(env) -> None:
    service, settings_service, clock, db = env
    settings_service.set_bot_setting(RETENTION_DAYS_SETTING, "30")
    add_entry(db, owner_id=OWNER, now=NOW - timedelta(days=31))  # older: pruned
    add_entry(db, owner_id=OWNER, now=NOW - timedelta(days=29))  # newer: kept

    assert service.prune() == 1
    remaining = db.assistant_action_log.list_for_owner(OWNER)
    assert len(remaining) == 1
    assert remaining[0].created_at == NOW - timedelta(days=29)


def test_prune_covers_every_owner(env) -> None:
    service, settings_service, _, db = env
    settings_service.set_bot_setting(RETENTION_DAYS_SETTING, "30")
    add_entry(db, owner_id=OWNER, now=NOW - timedelta(days=100))
    add_entry(db, owner_id=OWNER + 1, now=NOW - timedelta(days=100))
    assert service.prune() == 2


def test_prune_with_nothing_old_enough_does_nothing(env) -> None:
    service, _, _, db = env
    add_entry(db, owner_id=OWNER, now=NOW)
    assert service.prune() == 0
    assert len(db.assistant_action_log.list_for_owner(OWNER)) == 1


# -- task runs (WI-3.12) -----------------------------------------------------------------


def test_prune_also_removes_task_runs_older_than_the_cutoff(env) -> None:
    service, settings_service, _, db = env
    settings_service.set_bot_setting(RETENTION_DAYS_SETTING, "30")
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OWNER,
        due_at=NOW - timedelta(days=31),
        status="done",
        completed_at=NOW - timedelta(days=31),
    )
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OWNER,
        due_at=NOW - timedelta(days=29),
        status="done",
        completed_at=NOW - timedelta(days=29),
    )
    assert service.prune() == 1
    assert len(db.assistant_task_runs.list_for_task(OWNER, 1)) == 1


def test_prune_sums_action_log_and_task_run_counts(env) -> None:
    service, settings_service, _, db = env
    settings_service.set_bot_setting(RETENTION_DAYS_SETTING, "30")
    add_entry(db, owner_id=OWNER, now=NOW - timedelta(days=100))
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OWNER,
        due_at=NOW - timedelta(days=100),
        status="done",
        completed_at=NOW - timedelta(days=100),
    )
    assert service.prune() == 2


def test_prune_without_a_task_runs_repository_only_prunes_the_action_log(env) -> None:
    service, settings_service, clock, db = env
    settings_service.set_bot_setting(RETENTION_DAYS_SETTING, "30")
    service.task_runs = None  # matches a caller that never wired one in (backward compatible)
    add_entry(db, owner_id=OWNER, now=NOW - timedelta(days=100))
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OWNER,
        due_at=NOW - timedelta(days=100),
        status="done",
        completed_at=NOW - timedelta(days=100),
    )
    assert service.prune() == 1  # the action-log entry only
    assert len(db.assistant_task_runs.list_for_task(OWNER, 1)) == 1  # untouched
