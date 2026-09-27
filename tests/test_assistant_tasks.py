"""Tests for the owner task service (WI-3.1): lifecycle, recurrence, DST, isolation."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.database.db import Database
from app.database.util import parse_utc_iso, utc_iso
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_service import AssistantTaskService, TaskError
from app.services.settings_service import SettingsService

OWNER = 100000001
OTHER = 100000002
MINSK = "Europe/Minsk"  # UTC+3, no DST
NEW_YORK = "America/New_York"  # DST: 2026-03-08 forward, 2026-11-01 back


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def set(self, now: datetime) -> None:
        self._now = now


class FakeProfiles:
    default_timezone = MINSK

    def __init__(self) -> None:
        self.zones: dict[int, str] = {}

    def effective_timezone(self, user_id: int) -> str:
        return self.zones.get(user_id, self.default_timezone)


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


@pytest.fixture()
def env(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'tasks.db'}") as db:
        settings_service = SettingsService(
            db.settings, default_language="ru", default_greeting_hour=9
        )
        clock = FakeClock(utc(2026, 6, 1, 12, 0, 0))
        profiles = FakeProfiles()
        service = AssistantTaskService(
            repository=db.assistant_tasks,
            settings=AssistantSettings(settings_service),
            profile_service=profiles,
            clock=clock,
            runs=db.assistant_task_runs,
        )
        yield service, clock, profiles, db


# -- create ----------------------------------------------------------------------------


def test_create_timed_task_schedules_at_due_time(env) -> None:
    service, _, _, db = env
    task = service.create(
        OWNER, "  Позвонить маме ", utc(2026, 6, 2, 15, 30), False, None, "command"
    )
    assert task.title == "Позвонить маме"
    assert task.status == "open"
    assert task.due_at == task.next_check_at == utc(2026, 6, 2, 15, 30)
    with db.engine.connect() as conn:
        stored = conn.exec_driver_sql("SELECT due_at, created_at FROM assistant_tasks").one()
    assert stored == ("2026-06-02T15:30:00+00:00", "2026-06-01T12:00:00+00:00")


def test_create_untimed_task_is_never_scheduled(env) -> None:
    service, *_ = env
    task = service.create(OWNER, "Когда-нибудь", None, False, None, "chat")
    assert task.due_at is None and task.next_check_at is None


def test_date_only_task_gets_default_time_in_owner_zone(env) -> None:
    service, _, profiles, _ = env
    # 2026-06-05 in Minsk (UTC+3): default 09:00 local is 06:00 UTC.
    task = service.create(OWNER, "Отчёт", utc(2026, 6, 4, 21, 0), True, None, "command")
    assert task.due_at == utc(2026, 6, 5, 6, 0)
    profiles.zones[OTHER] = NEW_YORK
    other = service.create(OTHER, "Отчёт", utc(2026, 6, 5, 4, 0), True, None, "command")
    assert other.due_at == utc(2026, 6, 5, 13, 0)  # 09:00 EDT


@pytest.mark.parametrize(
    "kwargs",
    [
        {"title": "   "},
        {"title": "x" * 201},
        {"source": "telepathy"},
        {"due_utc": datetime(2026, 6, 2, 9, 0)},  # naive
        {"recurrence": "daily", "due_utc": None},
        {"recurrence": "monthly", "due_utc": utc(2026, 6, 2, 9, 0)},
        {"max_attempts": 0, "due_utc": utc(2026, 6, 2, 9, 0)},
    ],
)
def test_create_rejects_bad_input(env, kwargs) -> None:
    service, *_ = env
    args = {
        "title": "ok",
        "due_utc": utc(2026, 6, 2, 9, 0),
        "date_only": False,
        "recurrence": None,
        "source": "command",
    }
    args.update(kwargs)
    with pytest.raises(TaskError):
        service.create(OWNER, **args)


def test_title_of_exactly_200_characters_is_accepted(env) -> None:
    service, *_ = env
    assert len(service.create(OWNER, "x" * 200, None, False, None, "command").title) == 200


# -- done, snooze, drop ----------------------------------------------------------------


def test_complete_closes_a_one_off_task_once(env) -> None:
    service, clock, _, _ = env
    task = service.create(OWNER, "Купить хлеб", utc(2026, 6, 2, 9, 0), False, None, "command")
    clock.set(utc(2026, 6, 2, 9, 5))
    assert service.complete(OWNER, task.id) is True
    done = service.get(OWNER, task.id)
    assert done.status == "done"
    assert done.completed_at == utc(2026, 6, 2, 9, 5)
    assert done.next_check_at is None
    assert service.complete(OWNER, task.id) is False  # already changed


def test_snooze_reschedules_and_restarts_followups(env) -> None:
    service, clock, _, db = env
    task = service.create(OWNER, "Позвонить", utc(2026, 6, 1, 12, 0), False, None, "command")
    db.assistant_tasks.update_where(
        task.id,
        {},
        {
            "attempts": 2,
            "failure_count": 1,
            "lease_until": utc(2026, 6, 1, 12, 2),
            "lease_token": "ab12cd34",
        },
        now=clock.now(),
    )
    assert service.snooze(OWNER, task.id, 45) is True
    snoozed = service.get(OWNER, task.id)
    assert snoozed.status == "open"
    assert snoozed.next_check_at == utc(2026, 6, 1, 12, 45)
    assert snoozed.due_at == utc(2026, 6, 1, 12, 0)  # the due time itself is kept
    assert (snoozed.attempts, snoozed.failure_count) == (0, 0)
    assert snoozed.lease_until is None and snoozed.lease_token is None
    with pytest.raises(TaskError):
        service.snooze(OWNER, task.id, 0)


def test_drop_closes_the_task_and_blocks_further_changes(env) -> None:
    service, *_ = env
    task = service.create(OWNER, "Не нужно", utc(2026, 6, 2, 9, 0), False, None, "command")
    assert service.drop(OWNER, task.id) is True
    dropped = service.get(OWNER, task.id)
    assert dropped.status == "dropped" and dropped.next_check_at is None
    assert service.complete(OWNER, task.id) is False
    assert service.snooze(OWNER, task.id, 10) is False
    assert service.update(OWNER, task.id, title="x") is False  # update() cannot reopen a task


# -- reopen ------------------------------------------------------------------------------


def test_reopen_undoes_a_completed_task(env) -> None:
    service, clock, _, db = env
    task = service.create(OWNER, "Позвонить маме", utc(2026, 6, 2, 9, 0), False, None, "command")
    db.assistant_tasks.update_where(
        task.id, {}, {"attempts": 2, "failure_count": 1}, now=clock.now()
    )
    clock.set(utc(2026, 6, 2, 9, 5))
    assert service.complete(OWNER, task.id) is True

    clock.set(utc(2026, 6, 2, 9, 10))
    assert service.reopen(OWNER, task.id) is True
    reopened = service.get(OWNER, task.id)
    assert reopened.status == "open"
    assert reopened.due_at == reopened.next_check_at == utc(2026, 6, 2, 9, 0)  # due again now
    assert reopened.completed_at is None
    assert (reopened.attempts, reopened.failure_count) == (0, 0)


def test_reopen_undoes_a_dropped_task(env) -> None:
    service, *_ = env
    task = service.create(OWNER, "Не нужно", utc(2026, 6, 2, 9, 0), False, None, "command")
    assert service.drop(OWNER, task.id) is True
    assert service.reopen(OWNER, task.id) is True
    reopened = service.get(OWNER, task.id)
    assert reopened.status == "open" and reopened.next_check_at == utc(2026, 6, 2, 9, 0)


def test_reopen_of_an_untimed_task_stays_untimed(env) -> None:
    service, *_ = env
    task = service.create(OWNER, "Прочитать книгу", None, False, None, "command")
    service.complete(OWNER, task.id)
    assert service.reopen(OWNER, task.id) is True
    assert service.get(OWNER, task.id).next_check_at is None


def test_reopen_refuses_an_already_open_or_missing_task(env) -> None:
    service, *_ = env
    task = service.create(OWNER, "Открытая", utc(2026, 6, 2, 9, 0), False, None, "command")
    assert service.reopen(OWNER, task.id) is False
    assert service.reopen(OWNER, 999999) is False


def test_reopen_respects_owner_isolation(env) -> None:
    service, *_ = env
    task = service.create(OWNER, "Моя", utc(2026, 6, 2, 9, 0), False, None, "command")
    service.drop(OWNER, task.id)
    assert service.reopen(OTHER, task.id) is False
    assert service.get(OWNER, task.id).status == "dropped"


# -- edit ------------------------------------------------------------------------------


def test_edit_due_time_resets_followup_state(env) -> None:
    service, clock, _, db = env
    task = service.create(OWNER, "Встреча", utc(2026, 6, 1, 10, 0), False, None, "command")
    db.assistant_tasks.update_where(
        task.id,
        {},
        {"attempts": 3, "gave_up_at": utc(2026, 6, 1, 11, 0), "next_check_at": None},
        now=clock.now(),
    )
    assert service.update(OWNER, task.id, due_utc=utc(2026, 6, 3, 8, 0)) is True
    edited = service.get(OWNER, task.id)
    assert edited.due_at == edited.next_check_at == utc(2026, 6, 3, 8, 0)
    assert edited.attempts == 0 and edited.gave_up_at is None


def test_edit_title_only_keeps_schedule(env) -> None:
    service, *_ = env
    task = service.create(OWNER, "Старое", utc(2026, 6, 2, 9, 0), False, None, "command")
    assert service.update(OWNER, task.id, title="Новое") is True
    edited = service.get(OWNER, task.id)
    assert edited.title == "Новое" and edited.next_check_at == utc(2026, 6, 2, 9, 0)
    with pytest.raises(TaskError):
        service.update(OWNER, task.id, title="")


# -- recurrence ------------------------------------------------------------------------


def test_daily_task_rolls_forward_in_place(env) -> None:
    service, clock, _, db = env
    # 09:00 Minsk = 06:00 UTC each day.
    task = service.create(OWNER, "Зарядка", utc(2026, 6, 1, 6, 0), False, "daily", "command")
    db.assistant_tasks.update_where(task.id, {}, {"attempts": 2}, now=clock.now())
    clock.set(utc(2026, 6, 1, 6, 30))
    assert service.complete(OWNER, task.id) is True
    rolled = service.get(OWNER, task.id)
    assert rolled.status == "open" and rolled.completed_at is None
    assert rolled.due_at == rolled.next_check_at == utc(2026, 6, 2, 6, 0)
    assert rolled.attempts == 0
    assert len(service.list_tasks(OWNER)) == 1  # updated in place, no new row


# -- run history (WI-3.12) --------------------------------------------------------------


def test_completing_a_recurring_task_logs_a_done_run(env) -> None:
    service, clock, _, db = env
    task = service.create(OWNER, "Зарядка", utc(2026, 6, 1, 6, 0), False, "daily", "command")
    clock.set(utc(2026, 6, 1, 6, 30))
    assert service.complete(OWNER, task.id) is True

    stats, recent = service.run_history(OWNER, task.id)
    assert stats == {"done": 1, "missed": 0}
    assert len(recent) == 1
    (run,) = recent
    assert run.status == "done"
    assert run.due_at == utc(2026, 6, 1, 6, 0)  # the occurrence that just closed
    assert run.completed_at == utc(2026, 6, 1, 6, 30)
    # owner isolation
    assert service.run_history(OTHER, task.id) == ({"done": 0, "missed": 0}, [])


def test_completing_a_one_off_task_logs_no_run(env) -> None:
    """A one-off task's own row already keeps completed_at permanently; no run is needed."""

    service, clock, _, _ = env
    task = service.create(OWNER, "Купить хлеб", utc(2026, 6, 2, 9, 0), False, None, "command")
    service.complete(OWNER, task.id)
    assert service.run_history(OWNER, task.id) == ({"done": 0, "missed": 0}, [])


def test_run_history_with_no_repository_configured_is_empty(tmp_path: Path) -> None:
    """The ``runs`` param is optional; omitting it must not break complete()."""

    with Database(f"sqlite:///{tmp_path / 'no_runs.db'}") as db:
        settings_service = SettingsService(
            db.settings, default_language="ru", default_greeting_hour=9
        )
        service = AssistantTaskService(
            repository=db.assistant_tasks,
            settings=AssistantSettings(settings_service),
            profile_service=FakeProfiles(),
            clock=FakeClock(utc(2026, 6, 1, 6, 0)),
        )
        task = service.create(OWNER, "Зарядка", utc(2026, 6, 1, 6, 0), False, "daily", "command")
        assert service.complete(OWNER, task.id) is True  # never raises without a runs repository
        assert service.run_history(OWNER, task.id) == ({"done": 0, "missed": 0}, [])


def test_recurring_done_early_skips_to_the_occurrence_after_due(env) -> None:
    service, clock, _, _ = env
    task = service.create(OWNER, "Отчёт", utc(2026, 6, 10, 6, 0), False, "daily", "command")
    clock.set(utc(2026, 6, 1, 12, 0))  # long before it is due
    service.complete(OWNER, task.id)
    assert service.get(OWNER, task.id).due_at == utc(2026, 6, 11, 6, 0)


def test_weekdays_recurrence_skips_the_weekend(env) -> None:
    service, clock, _, _ = env
    friday = utc(2026, 6, 5, 6, 0)  # 2026-06-05 is a Friday
    task = service.create(OWNER, "Стендап", friday, False, "weekdays", "command")
    clock.set(utc(2026, 6, 5, 7, 0))
    service.complete(OWNER, task.id)
    assert service.get(OWNER, task.id).due_at == utc(2026, 6, 8, 6, 0)  # Monday


def test_weekly_recurrence_targets_the_named_weekday(env) -> None:
    service, clock, _, _ = env
    task = service.create(OWNER, "План", utc(2026, 6, 1, 6, 0), False, "weekly:mon", "command")
    assert task.recurrence == "weekly:MON"
    clock.set(utc(2026, 6, 1, 6, 5))
    service.complete(OWNER, task.id)
    assert service.get(OWNER, task.id).due_at == utc(2026, 6, 8, 6, 0)


def test_recurrence_keeps_local_wall_time_across_spring_dst(env) -> None:
    service, clock, profiles, _ = env
    profiles.zones[OWNER] = NEW_YORK
    # 09:00 EST on 2026-03-07 is 14:00 UTC; the next day is EDT, so 09:00 is 13:00 UTC.
    task = service.create(OWNER, "Йога", utc(2026, 3, 7, 14, 0), False, "daily", "command")
    clock.set(utc(2026, 3, 7, 15, 0))
    service.complete(OWNER, task.id)
    assert service.get(OWNER, task.id).due_at == utc(2026, 3, 8, 13, 0)


def test_recurrence_keeps_local_wall_time_across_autumn_dst(env) -> None:
    service, clock, profiles, _ = env
    profiles.zones[OWNER] = NEW_YORK
    task = service.create(OWNER, "Йога", utc(2026, 10, 31, 13, 0), False, "daily", "command")
    clock.set(utc(2026, 10, 31, 14, 0))
    service.complete(OWNER, task.id)
    assert service.get(OWNER, task.id).due_at == utc(2026, 11, 1, 14, 0)  # 09:00 EST


def test_local_time_inside_a_dst_gap_moves_forward(env) -> None:
    service, clock, profiles, _ = env
    profiles.zones[OWNER] = NEW_YORK
    # 02:30 EST on 2026-03-07 is 07:30 UTC. On 2026-03-08 02:30 does not exist locally.
    task = service.create(OWNER, "Ночью", utc(2026, 3, 7, 7, 30), False, "daily", "command")
    clock.set(utc(2026, 3, 7, 8, 0))
    service.complete(OWNER, task.id)
    assert service.get(OWNER, task.id).due_at == utc(2026, 3, 8, 7, 30)  # 03:30 EDT


# -- isolation, ordering, races --------------------------------------------------------


def test_tasks_are_isolated_per_owner(env) -> None:
    service, *_ = env
    mine = service.create(OWNER, "Моя", utc(2026, 6, 2, 9, 0), False, None, "command")
    assert service.get(OTHER, mine.id) is None
    assert service.complete(OTHER, mine.id) is False
    assert service.drop(OTHER, mine.id) is False
    assert service.snooze(OTHER, mine.id, 10) is False
    assert service.list_tasks(OTHER) == []
    assert service.get(OWNER, mine.id).status == "open"


def test_list_orders_by_due_time_with_untimed_last(env) -> None:
    service, *_ = env
    service.create(OWNER, "без времени", None, False, None, "command")
    service.create(OWNER, "позже", utc(2026, 6, 9, 9, 0), False, None, "command")
    service.create(OWNER, "раньше", utc(2026, 6, 2, 9, 0), False, None, "command")
    assert [t.title for t in service.list_tasks(OWNER)] == ["раньше", "позже", "без времени"]


def test_list_hides_closed_tasks_unless_asked(env) -> None:
    service, *_ = env
    task = service.create(OWNER, "Готово", utc(2026, 6, 2, 9, 0), False, None, "command")
    service.complete(OWNER, task.id)
    assert service.list_tasks(OWNER) == []
    assert len(service.list_tasks(OWNER, include_closed=True)) == 1


def test_stale_conditional_update_matches_no_rows(env) -> None:
    """A send confirmation holding an old lease token must not overwrite a snooze."""

    service, clock, _, db = env
    task = service.create(OWNER, "Гонка", utc(2026, 6, 1, 12, 0), False, None, "command")
    db.assistant_tasks.update_where(
        task.id,
        {},
        {"lease_token": "aaaa1111", "lease_until": utc(2026, 6, 1, 12, 2)},
        now=clock.now(),
    )
    service.snooze(OWNER, task.id, 30)  # clears the lease
    matched = db.assistant_tasks.update_where(
        task.id,
        {"status": "open", "lease_token": "aaaa1111"},
        {"attempts": 1},
        now=clock.now(),
    )
    assert matched == 0
    assert service.get(OWNER, task.id).attempts == 0


def test_stored_timestamps_sort_chronologically_as_text(env) -> None:
    service, _, _, db = env
    moments = [utc(2026, 12, 31, 23, 59, 59), utc(2026, 1, 2, 3, 4, 5), utc(2026, 6, 15, 12, 0, 0)]
    for moment in moments:
        service.create(OWNER, "t", moment, False, None, "command")
    with db.engine.connect() as conn:
        rows = [
            r[0] for r in conn.exec_driver_sql("SELECT due_at FROM assistant_tasks ORDER BY due_at")
        ]
    assert [parse_utc_iso(r) for r in rows] == sorted(moments)


def test_utc_iso_rejects_naive_and_normalizes_offsets() -> None:
    with pytest.raises(ValueError):
        utc_iso(datetime(2026, 6, 1, 12, 0))
    plus_three = datetime(2026, 6, 1, 15, 0, tzinfo=UTC) + timedelta(0)
    assert utc_iso(plus_three.astimezone()) == "2026-06-01T15:00:00+00:00"


# -- settings and timezone fallbacks ---------------------------------------------------


def test_invalid_timezone_falls_back_to_default_and_logs_once(env, caplog) -> None:
    service, _, profiles, _ = env
    profiles.zones[OWNER] = "Mars/Olympus"
    with caplog.at_level(logging.WARNING):
        first = service.owner_zone(OWNER)
        second = service.owner_zone(OWNER)
    assert str(first) == str(second) == MINSK
    assert sum("Invalid timezone" in r.message for r in caplog.records) == 1


def test_invalid_setting_falls_back_to_default_and_logs_once(tmp_path, caplog) -> None:
    with Database(f"sqlite:///{tmp_path / 's.db'}") as db:
        settings_service = SettingsService(
            db.settings, default_language="ru", default_greeting_hour=9
        )
        settings = AssistantSettings(settings_service)
        assert settings.get_int("assistant_followup_interval_min", OWNER) == 30
        settings.set("assistant_followup_interval_min", OWNER, "soon")
        settings.set("assistant_default_time", OWNER, "25:99")
        settings.set("assistant_blocked", OWNER, "maybe")
        with caplog.at_level(logging.WARNING):
            assert settings.get_int("assistant_followup_interval_min", OWNER) == 30
            assert settings.get_int("assistant_followup_interval_min", OWNER) == 30
            assert settings.get_time("assistant_default_time", OWNER).hour == 9
            assert settings.get_bool("assistant_blocked", OWNER) is False
        assert sum("soon" in r.message for r in caplog.records) == 1
        # Settings are per owner: another owner still sees the default.
        assert settings.get_str("assistant_followup_interval_min", OTHER) == "30"
        with pytest.raises(KeyError):
            settings.set("no_such_key", OWNER, "1")


def test_max_attempts_uses_the_setting_unless_the_task_overrides_it(env) -> None:
    service, _, _, _ = env
    default_task = service.create(OWNER, "a", utc(2026, 6, 2, 9, 0), False, None, "command")
    custom = service.create(
        OWNER, "b", utc(2026, 6, 2, 9, 0), False, None, "command", max_attempts=1
    )
    assert service.effective_max_attempts(default_task) == 3
    assert service.effective_max_attempts(custom) == 1
