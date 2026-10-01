"""Executor and heartbeat tests (WI-3.4, WI-3.5): one test per row of ARCHITECTURE section 5.2.

Fixed clock: Saturday 2026-09-26 14:00 in Europe/Minsk (UTC+3, no DST). Quiet hours 22:00-08:00
are on by default, so tests that need to run at night move the clock on purpose.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.exc import OperationalError
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from app.database.db import Database
from app.database.util import utc_iso
from app.handlers.tasks import note_owner_activity
from app.jobs import assistant_jobs
from app.services.assistant_actions import (
    ActionExecutor,
    NotifyOwner,
    TickContext,
)
from app.services.assistant_heartbeat_service import (
    STORM_THRESHOLD,
    AssistantHeartbeatService,
    RuleDecider,
)
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_capture import AssistantTaskCapture, TaskCaptureStore
from app.services.assistant_task_service import AssistantTaskService
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock, FakeProfiles

OWNER = 100000001
SECOND = 100000002
STRANGER = 100000009
MINSK = ZoneInfo("Europe/Minsk")


def local(y, mo, d, h, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=MINSK).astimezone(UTC)


NOW = local(2026, 9, 26, 14, 0)
DUE = local(2026, 9, 26, 13, 0)  # already due at the fixed clock


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, list]] = []
        self.fail: Exception | None = None
        self.on_send = None

    async def send(self, owner_id, text, buttons) -> None:
        if self.on_send is not None:
            await self.on_send(owner_id)
        if self.fail is not None:
            raise self.fail
        self.sent.append((owner_id, text, buttons))

    @property
    def texts(self) -> list[str]:
        return [text for _, text, _ in self.sent]


@dataclass
class Env:
    db: Database
    tasks: AssistantTaskService
    clock: FakeClock
    notifier: FakeNotifier
    executor: ActionExecutor
    heartbeat: AssistantHeartbeatService
    settings: AssistantSettings
    settings_service: SettingsService
    followups: list

    def add(self, due, title="задача", owner=OWNER, **fields):
        recurrence = fields.pop("recurrence", None)
        task = self.tasks.create(owner, title, due, False, recurrence, "command")
        if fields:
            self.db.assistant_tasks.update_where(task.id, {}, fields, now=self.clock.now())
        return self.db.assistant_tasks.get(task.id)

    def get(self, task):
        return self.db.assistant_tasks.get(task.id)

    def advance(self, **delta) -> None:
        self.clock.set(self.clock.now() + timedelta(**delta))

    def log(self, owner=OWNER) -> list[tuple[str, str]]:
        entries = self.db.assistant_action_log.list_for_owner(owner, limit=500)
        return [(e.action_type, e.outcome) for e in reversed(entries)]

    async def tick(self) -> None:
        await self.heartbeat.tick()


@pytest.fixture()
def env(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'heartbeat.db'}") as db:
        settings_service = SettingsService(
            db.settings, default_language="ru", default_greeting_hour=9
        )
        settings = AssistantSettings(settings_service)
        clock = FakeClock(NOW)
        tasks = AssistantTaskService(
            repository=db.assistant_tasks,
            settings=settings,
            profile_service=FakeProfiles(),
            clock=clock,
            runs=db.assistant_task_runs,
        )
        notifier = FakeNotifier()
        followups: list = []
        executor = ActionExecutor(
            tasks=tasks,
            action_log=db.assistant_action_log,
            notifier=notifier,
            settings=settings,
            clock=clock,
            on_followup_sent=followups.append,
            sleep=AsyncMock(),
        )
        heartbeat = AssistantHeartbeatService(
            tasks=tasks,
            executor=executor,
            decider=RuleDecider(tasks),
            settings=settings,
            settings_service=settings_service,
            admin_user_ids={OWNER, SECOND},
            clock=clock,
        )
        yield Env(
            db, tasks, clock, notifier, executor, heartbeat, settings, settings_service, followups
        )


# -- selection and the send-ok path ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_due_task_is_sent_once_with_buttons_and_rescheduled(env) -> None:
    task = env.add(DUE, "позвонить маме")
    await env.tick()

    ((owner, text, buttons),) = env.notifier.sent
    assert owner == OWNER and "Напоминание" in text and "позвонить маме" in text
    data = [d for row in buttons for _, d in row]
    assert data == [
        f"task:done:{task.id}",
        f"task:drop:{task.id}",
        f"task:snooze:{task.id}:15",
        f"task:snooze:{task.id}:60",
        f"task:snooze:{task.id}:180",
    ]
    sent = env.get(task)
    assert sent.attempts == 1 and sent.failure_count == 0
    assert sent.last_notified_at == NOW
    assert sent.next_check_at == NOW + timedelta(minutes=30)
    assert sent.lease_until is None and sent.lease_token is None
    assert env.log() == [("NotifyOwner", "executed")]


@pytest.mark.asyncio
async def test_a_task_that_is_not_due_yet_is_not_sent(env) -> None:
    env.add(local(2026, 9, 26, 15, 0))
    await env.tick()
    assert env.notifier.sent == [] and env.log() == []  # a NoOp tick writes no log rows


@pytest.mark.asyncio
async def test_an_untimed_or_closed_task_is_never_pushed(env) -> None:
    env.add(None, "без срока")
    done = env.add(DUE, "готово")
    env.tasks.complete(OWNER, done.id)
    await env.tick()
    assert env.notifier.sent == []


@pytest.mark.asyncio
async def test_followups_escalate_then_the_task_gives_up_once(env) -> None:
    task = env.add(DUE)
    for expected in ("Напоминание", "Напоминаю ещё раз", "Последнее напоминание"):
        await env.tick()
        assert expected in env.notifier.texts[-1]
        env.advance(minutes=30)

    gave_up = env.get(task)
    assert gave_up.attempts == 3 and gave_up.gave_up_at is not None
    assert gave_up.next_check_at is None and gave_up.status == "open"  # open, never selected
    await env.tick()
    env.advance(hours=5)  # evening: the gave-up task appears in the end-of-day digest instead
    await env.tick()
    reminders = [text for text in env.notifier.texts if "Итоги дня" not in text]
    assert len(reminders) == 3 and len(env.notifier.sent) == 4
    assert env.followups == [OWNER, OWNER]  # attempts 2 and 3 count as follow-ups


@pytest.mark.asyncio
async def test_a_single_attempt_task_sends_one_message_worded_as_last(env) -> None:
    task = env.add(DUE, max_attempts=1)
    await env.tick()
    assert "Последнее напоминание" in env.notifier.texts[0]
    assert env.get(task).gave_up_at == NOW and env.get(task).next_check_at is None


@pytest.mark.asyncio
async def test_the_ignored_streak_stretches_the_followup_interval(env) -> None:
    env.settings.set("assistant_ignored_streak", OWNER, "2")
    task = env.add(DUE)
    await env.tick()
    assert env.get(task).next_check_at == NOW + timedelta(minutes=30 * 2**2)


@pytest.mark.asyncio
async def test_a_recurring_task_that_gave_up_rolls_forward_at_its_next_occurrence(env) -> None:
    # 09:00 Minsk daily; due yesterday so the first tick is immediate.
    task = env.add(local(2026, 9, 25, 9, 0), "зарядка", recurrence="daily")
    env.db.assistant_tasks.update_where(task.id, {}, {"attempts": 2}, now=NOW)
    await env.tick()  # third and last message
    gave_up = env.get(task)
    assert gave_up.gave_up_at == NOW
    assert gave_up.next_check_at == local(2026, 9, 27, 9, 0)  # the next occurrence, not NULL

    env.clock.set(local(2026, 9, 27, 9, 0))
    await env.tick()  # roll-forward only: the old occurrence counts as missed
    rolled = env.get(task)
    assert rolled.due_at == rolled.next_check_at == local(2026, 9, 27, 9, 0)
    assert (rolled.attempts, rolled.gave_up_at) == (0, None)
    assert len(env.notifier.sent) == 1
    await env.tick()
    assert len(env.notifier.sent) == 2 and "Напоминание" in env.notifier.texts[-1]
    assert ("UpdateTask", "executed") in env.log()


@pytest.mark.asyncio
async def test_a_recurring_task_that_gave_up_logs_a_missed_run(env) -> None:
    """WI-3.12: giving up on one occurrence is otherwise lost once the series rolls past it."""

    task = env.add(local(2026, 9, 25, 9, 0), "зарядка", recurrence="daily")
    env.db.assistant_tasks.update_where(task.id, {}, {"attempts": 2}, now=NOW)
    await env.tick()  # third and last message: gives up on the 2026-09-25 09:00 occurrence

    stats, recent = env.tasks.run_history(OWNER, task.id)
    assert stats == {"done": 0, "missed": 1}
    (run,) = recent
    assert run.status == "missed"
    assert run.due_at == local(2026, 9, 25, 9, 0)
    assert run.completed_at == NOW  # the give-up instant


@pytest.mark.asyncio
async def test_a_one_off_task_that_gave_up_logs_no_run(env) -> None:
    """A one-off task never rolls forward: its own row keeps gave_up_at, no run is needed."""

    task = env.add(DUE)
    for _ in range(3):
        await env.tick()
        env.advance(minutes=30)
    assert env.get(task).gave_up_at is not None
    assert env.tasks.run_history(OWNER, task.id) == ({"done": 0, "missed": 0}, [])


# -- failed sends ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_network_failure_keeps_attempts_and_backs_off_30s_then_2m(env) -> None:
    task = env.add(DUE)
    env.notifier.fail = NetworkError("boom")
    await env.tick()
    first = env.get(task)
    assert (first.attempts, first.failure_count) == (0, 1)
    assert first.next_check_at == NOW + timedelta(seconds=30)
    assert first.lease_until is None and first.lease_token is None

    env.advance(seconds=30)
    await env.tick()
    assert env.get(task).failure_count == 2
    assert env.get(task).next_check_at == env.clock.now() + timedelta(minutes=2)

    env.notifier.fail = None
    env.advance(minutes=2)
    await env.tick()
    ok = env.get(task)
    assert (ok.attempts, ok.failure_count) == (1, 0) and len(env.notifier.sent) == 1
    assert [outcome for _, outcome in env.log()] == [
        "failed:network",
        "failed:network",
        "executed",
    ]


@pytest.mark.asyncio
async def test_retry_after_waits_the_stated_time_plus_a_second(env) -> None:
    task = env.add(DUE)
    env.notifier.fail = RetryAfter(5)
    await env.tick()
    failed = env.get(task)
    assert failed.attempts == 0 and failed.failure_count == 1
    assert failed.next_check_at == NOW + timedelta(seconds=6)
    assert env.log() == [("NotifyOwner", "failed:retry_after")]


@pytest.mark.asyncio
async def test_a_send_that_exceeds_the_timeout_counts_as_a_network_failure(env) -> None:
    task = env.add(DUE)

    async def slow(_owner):
        await asyncio.sleep(1)

    env.notifier.on_send = slow
    env.executor.SEND_TIMEOUT = 0.05
    await env.tick()
    failed = env.get(task)
    assert (failed.attempts, failed.failure_count) == (0, 1)
    assert failed.next_check_at == NOW + timedelta(seconds=30)
    assert env.log() == [("NotifyOwner", "failed:network")]


@pytest.mark.asyncio
async def test_bad_request_retries_after_the_interval_and_gives_up_at_five(env) -> None:
    task = env.add(DUE)
    env.notifier.fail = BadRequest("chat not found")
    for count in range(1, 5):
        await env.tick()
        assert env.get(task).failure_count == count
        assert env.get(task).next_check_at == env.clock.now() + timedelta(minutes=30)
        env.advance(minutes=30)
    await env.tick()
    final = env.get(task)
    assert final.failure_count == 5 and final.next_check_at is None and final.attempts == 0
    outcomes = [outcome for _, outcome in env.log()]
    assert outcomes == ["failed:bad_request"] * 4 + ["failed:giving_up"]


@pytest.mark.asyncio
async def test_forbidden_blocks_probes_every_six_hours_and_clears_on_activity(env) -> None:
    task = env.add(DUE)
    env.notifier.fail = Forbidden("bot was blocked by the user")
    await env.tick()
    assert env.settings.get_bool("assistant_blocked", OWNER)
    assert env.get(task).attempts == 0 and env.get(task).lease_token is None
    assert env.log() == [("NotifyOwner", "failed:forbidden")]

    env.advance(minutes=1)
    await env.tick()  # blocked, the probe is not due yet
    assert env.notifier.sent == [] and len(env.log()) == 1

    env.advance(hours=6)
    await env.tick()  # one probe, fails again, and is not logged a second time
    assert env.log() == [("NotifyOwner", "failed:forbidden")]

    update = MagicMock()
    update.effective_user.id = OWNER
    context = MagicMock()
    context.bot_data = {
        "admin_user_ids": {OWNER},
        "assistant_task_service": env.tasks,
        "assistant_task_capture": AssistantTaskCapture(
            store=TaskCaptureStore(env.clock), tasks=env.tasks, settings=env.settings
        ),
    }
    await note_owner_activity(update, context)  # any update from the owner
    assert not env.settings.get_bool("assistant_blocked", OWNER)

    env.notifier.fail = None
    await env.tick()
    assert len(env.notifier.sent) == 1 and env.get(task).attempts == 1


# -- leases, races and crashes -----------------------------------------------------------


def _ctx(env, task, owner=OWNER) -> TickContext:
    return TickContext(owner, env.clock.now(), "run", "ru", (env.get(task),))


@pytest.mark.asyncio
async def test_two_executors_send_one_notification_for_one_task(env) -> None:
    task = env.add(DUE)
    other_notifier = FakeNotifier()
    other = ActionExecutor(
        tasks=env.tasks,
        action_log=env.db.assistant_action_log,
        notifier=other_notifier,
        settings=env.settings,
        clock=env.clock,
        sleep=AsyncMock(),
    )
    ctx, action = _ctx(env, task), NotifyOwner("due", (task.id,))

    async def during_send(_owner):  # the second executor runs while the first send is in flight
        await other.execute(action, ctx)

    env.notifier.on_send = during_send
    await env.executor.execute(action, ctx)
    assert len(env.notifier.sent) == 1 and other_notifier.sent == []
    assert ("NotifyOwner", "suppressed:lease_lost") in env.log()
    assert env.get(task).attempts == 1


@pytest.mark.asyncio
async def test_a_snooze_pressed_during_a_send_is_not_overwritten(env) -> None:
    task = env.add(DUE)
    ctx, action = _ctx(env, task), NotifyOwner("due", (task.id,))

    async def press_snooze(_owner):
        env.tasks.snooze(OWNER, task.id, 60)

    env.notifier.on_send = press_snooze
    await env.executor.execute(action, ctx)
    after = env.get(task)
    assert after.next_check_at == NOW + timedelta(minutes=60)  # the snooze survived
    assert after.attempts == 0 and after.lease_token is None
    assert ("NotifyOwner", "suppressed:lease_lost") in env.log()


@pytest.mark.asyncio
async def test_a_recurring_done_pressed_during_a_send_is_not_overwritten(env) -> None:
    task = env.add(local(2026, 9, 26, 9, 0), "зарядка", recurrence="daily")
    ctx, action = _ctx(env, task), NotifyOwner("due", (task.id,))

    async def press_done(_owner):
        env.tasks.complete(OWNER, task.id)

    env.notifier.on_send = press_done
    await env.executor.execute(action, ctx)
    after = env.get(task)
    assert after.due_at == after.next_check_at == local(2026, 9, 27, 9, 0)
    assert after.attempts == 0


@pytest.mark.asyncio
async def test_a_crash_after_send_causes_at_most_one_duplicate_and_never_a_loss(env) -> None:
    task = env.add(DUE)
    healthy_confirm = env.executor._confirm
    env.executor._confirm = AsyncMock(side_effect=RuntimeError("process died"))
    await env.tick()
    assert len(env.notifier.sent) == 1 and env.get(task).lease_token is not None

    env.advance(seconds=60)
    await env.tick()  # the lease is still alive: no duplicate yet
    assert len(env.notifier.sent) == 1

    env.advance(seconds=61)  # the lease (120 s) has expired
    env.executor._confirm = healthy_confirm  # a healthy restart
    await env.tick()
    assert len(env.notifier.sent) == 2  # exactly one duplicate, and nothing was lost
    assert env.get(task).attempts == 1


@pytest.mark.asyncio
async def test_a_locked_database_at_lease_time_skips_the_task_and_changes_nothing(env) -> None:
    task = env.add(DUE)
    locked = OperationalError("UPDATE", {}, Exception("database is locked"))
    env.db.assistant_tasks.try_lease = MagicMock(side_effect=locked)
    await env.tick()
    after = env.get(task)
    assert env.notifier.sent == [] and (after.attempts, after.failure_count) == (0, 0)
    assert after.next_check_at == DUE and after.lease_token is None
    assert env.log() == []


@pytest.mark.asyncio
async def test_a_locked_database_at_confirmation_is_retried_and_never_a_failed_send(env) -> None:
    task = env.add(DUE)
    real = env.db.assistant_tasks.update_where
    locked = OperationalError("UPDATE", {}, Exception("database is locked"))
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise locked
        return real(*args, **kwargs)

    env.db.assistant_tasks.update_where = flaky
    await env.tick()
    assert calls["n"] == 3 and env.get(task).attempts == 1 and env.get(task).failure_count == 0
    assert env.executor._sleep.await_count == 2  # 200 ms between retries


@pytest.mark.asyncio
async def test_a_confirmation_that_stays_locked_is_logged_and_the_lease_expires(env) -> None:
    task = env.add(DUE)
    locked = OperationalError("UPDATE", {}, Exception("database is locked"))
    env.db.assistant_tasks.update_where = MagicMock(side_effect=locked)
    await env.tick()
    assert len(env.notifier.sent) == 1
    assert ("NotifyOwner", "failed:confirm") in env.log()
    assert env.db.assistant_tasks.update_where.call_count == 3
    assert env.get(task).failure_count == 0  # never counted as a failed send


# -- pause, quiet hours, cap -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_paused_owner_is_skipped_with_nothing_leased_or_logged(env) -> None:
    task = env.add(DUE)
    env.settings.set("assistant_paused_until", OWNER, utc_iso(NOW + timedelta(hours=1)))
    await env.tick()
    assert env.notifier.sent == [] and env.log() == []
    assert env.get(task).next_check_at == DUE and env.get(task).lease_token is None

    env.settings.set("assistant_paused_until", OWNER, "")
    env.settings.set("assistant_auto_paused", OWNER, "1")
    await env.tick()
    assert env.notifier.sent == []

    env.settings.set("assistant_auto_paused", OWNER, "0")
    await env.tick()
    assert len(env.notifier.sent) == 1  # resumed


@pytest.mark.asyncio
async def test_an_expired_pause_no_longer_blocks(env) -> None:
    env.add(DUE)
    env.settings.set("assistant_paused_until", OWNER, utc_iso(NOW - timedelta(minutes=1)))
    await env.tick()
    assert len(env.notifier.sent) == 1


@pytest.mark.asyncio
async def test_the_heartbeat_can_be_switched_off_per_owner(env) -> None:
    env.add(DUE)
    env.settings.set("assistant_heartbeat_enabled", OWNER, "0")
    await env.tick()
    assert env.notifier.sent == []


@pytest.mark.asyncio
async def test_quiet_hours_defer_to_the_end_of_the_window_with_one_log_row(env) -> None:
    env.clock.set(local(2026, 9, 26, 23, 0))
    first = env.add(local(2026, 9, 26, 22, 0), "первая")
    second = env.add(local(2026, 9, 26, 22, 30), "вторая")
    await env.tick()

    morning = local(2026, 9, 27, 8, 0)
    assert env.notifier.sent == []
    assert env.get(first).next_check_at == morning and env.get(second).next_check_at == morning
    assert env.log() == [("Defer", "deferred:quiet_hours")]  # one row for both tasks
    entry = env.db.assistant_action_log.list_for_owner(OWNER)[0]
    assert entry.payload == {"count": 2, "until": utc_iso(morning)}

    env.advance(minutes=30)
    await env.tick()
    assert env.log() == [("Defer", "deferred:quiet_hours")]  # not one row per tick

    env.clock.set(morning)
    await env.tick()
    assert len(env.notifier.sent) == 2  # nothing was dropped


@pytest.mark.asyncio
async def test_deferral_skips_rows_that_are_leased_meanwhile(env) -> None:
    env.clock.set(local(2026, 9, 26, 23, 0))
    free = env.add(local(2026, 9, 26, 22, 0), "свободная")
    busy = env.add(local(2026, 9, 26, 22, 0), "занятая")
    now = env.clock.now()
    selected = env.db.assistant_tasks.select_due(OWNER, now)
    env.db.assistant_tasks.try_lease(
        busy.id, busy.next_check_at, now, now + timedelta(seconds=120), "aaaa1111"
    )
    env.executor.admit(OWNER, now, selected, "run")
    assert env.get(free).next_check_at == local(2026, 9, 27, 8, 0)
    assert env.get(busy).next_check_at == local(2026, 9, 26, 22, 0)  # untouched


@pytest.mark.asyncio
async def test_quiet_hours_allow_due_lets_explicit_time_reminders_through(env) -> None:
    env.clock.set(local(2026, 9, 26, 23, 0))
    env.settings.set("assistant_quiet_hours_allow_due", OWNER, "1")
    explicit = env.add(local(2026, 9, 26, 23, 0), "в срок")
    followup = env.add(local(2026, 9, 26, 22, 0), "повтор", attempts=1)
    env.db.assistant_tasks.update_where(
        followup.id, {}, {"next_check_at": local(2026, 9, 26, 22, 30)}, now=NOW
    )
    await env.tick()
    assert len(env.notifier.sent) == 1 and "в срок" in env.notifier.texts[0]
    assert env.get(followup).next_check_at == local(2026, 9, 27, 8, 0)  # the follow-up waits
    assert env.get(explicit).attempts == 1


@pytest.mark.asyncio
async def test_quiet_hours_can_be_turned_off_or_are_defaulted_when_invalid(env) -> None:
    env.clock.set(local(2026, 9, 26, 23, 0))
    env.settings.set("assistant_quiet_hours", OWNER, "")
    env.add(local(2026, 9, 26, 22, 0))
    await env.tick()
    assert len(env.notifier.sent) == 1

    env.settings.set("assistant_quiet_hours", OWNER, "banana")  # invalid: default 22:00-08:00
    env.add(local(2026, 9, 26, 22, 0), "ещё")
    await env.tick()
    assert len(env.notifier.sent) == 1


@pytest.mark.asyncio
async def test_the_daily_cap_stops_sends_then_defers_to_midnight_with_one_log_row(env) -> None:
    env.settings.set("assistant_quiet_hours", OWNER, "")
    env.settings.set("assistant_daily_notification_cap", OWNER, "2")
    tasks = [env.add(local(2026, 9, 26, 13, m), f"задача {m}") for m in (0, 10, 20)]
    await env.tick()
    assert len(env.notifier.sent) == 2
    assert ("NotifyOwner", "suppressed:cap") in env.log()
    assert env.get(tasks[2]).attempts == 0  # untouched, not lost

    env.advance(minutes=1)
    await env.tick()
    midnight = local(2026, 9, 27, 0, 0)
    assert env.get(tasks[2]).next_check_at == midnight
    assert [o for _, o in env.log()].count("deferred:cap") == 1
    env.advance(minutes=1)
    await env.tick()
    assert [o for _, o in env.log()].count("deferred:cap") == 1  # deduplicated

    env.clock.set(midnight)
    await env.tick()  # a new local day: the counter starts again, two more may go out
    assert len(env.notifier.sent) == 4
    # A first reminder goes before follow-ups, so the cap does not starve the new task.
    assert "Напоминание #3: задача 20" in env.notifier.texts[2]


# -- storm digest ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_more_than_five_due_tasks_become_one_digest_that_is_not_repeated(env) -> None:
    tasks = [env.add(local(2026, 9, 26, 12, m), f"задача {m}") for m in range(STORM_THRESHOLD + 7)]
    await env.tick()
    ((owner, text, buttons),) = env.notifier.sent
    assert owner == OWNER and "Накопилось задач: 12" in text and buttons == []
    assert text.count("\n#") == 10 and "…и ещё 2" in text  # ten shown, the rest counted
    assert all(env.get(t).attempts == 1 for t in tasks)  # every task, not only the shown ones

    env.advance(minutes=1)
    await env.tick()
    assert len(env.notifier.sent) == 1  # the next tick does not repeat the digest
    assert env.log() == [("NotifyOwner", "executed")]  # one notification, counted once


@pytest.mark.asyncio
async def test_five_due_tasks_are_still_sent_one_by_one(env) -> None:
    for m in range(STORM_THRESHOLD):
        env.add(local(2026, 9, 26, 12, m), f"задача {m}")
    await env.tick()
    assert len(env.notifier.sent) == STORM_THRESHOLD


@pytest.mark.asyncio
async def test_a_digest_counts_once_against_the_daily_cap(env) -> None:
    env.settings.set("assistant_quiet_hours", OWNER, "")
    env.settings.set("assistant_daily_notification_cap", OWNER, "1")
    for m in range(8):
        env.add(local(2026, 9, 26, 12, m), f"задача {m}")
    await env.tick()
    assert len(env.notifier.sent) == 1 and "Накопилось" in env.notifier.texts[0]


# -- owners, isolation and resilience ----------------------------------------------------


@pytest.mark.asyncio
async def test_each_owner_only_gets_their_own_tasks_and_strangers_get_nothing(env) -> None:
    env.add(DUE, "мои", owner=OWNER)
    env.add(DUE, "чужие", owner=SECOND)
    env.add(DUE, "посторонний", owner=STRANGER)  # not in admin_user_ids
    await env.tick()
    by_owner = {owner: text for owner, text, _ in env.notifier.sent}
    assert set(by_owner) == {OWNER, SECOND}
    assert "мои" in by_owner[OWNER] and "чужие" in by_owner[SECOND]
    assert env.log(STRANGER) == []


@pytest.mark.asyncio
async def test_an_error_in_one_owner_does_not_stop_the_others(env) -> None:
    env.add(DUE, "первого", owner=OWNER)
    env.add(DUE, "второго", owner=SECOND)
    real = env.heartbeat.decider

    class Broken:
        def decide(self, ctx):
            if ctx.owner_id == OWNER:
                raise RuntimeError("decider bug")
            return real.decide(ctx)

    env.heartbeat.decider = Broken()
    await env.tick()
    assert [owner for owner, _, _ in env.notifier.sent] == [SECOND]
    assert env.heartbeat.counters["errors"] == 1


@pytest.mark.asyncio
async def test_an_error_in_one_action_does_not_stop_the_others(env) -> None:
    env.add(local(2026, 9, 26, 12, 0), "упадёт")
    env.add(local(2026, 9, 26, 12, 5), "дойдёт")
    real = env.executor.execute
    calls = {"n": 0}

    async def flaky(action, ctx):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        await real(action, ctx)

    env.executor.execute = flaky
    await env.tick()
    assert len(env.notifier.sent) == 1 and "дойдёт" in env.notifier.texts[0]


@pytest.mark.asyncio
async def test_a_restart_picks_up_overdue_tasks_on_the_first_tick(env) -> None:
    yesterday = env.add(local(2026, 9, 25, 9, 0), "вчерашняя")
    fresh = AssistantHeartbeatService(  # a new process: no state except the database
        tasks=env.tasks,
        executor=env.executor,
        decider=RuleDecider(env.tasks),
        settings=env.settings,
        settings_service=env.settings_service,
        admin_user_ids={OWNER},
        clock=env.clock,
    )
    await fresh.tick()
    assert len(env.notifier.sent) == 1 and env.get(yesterday).attempts == 1


@pytest.mark.asyncio
async def test_every_tick_records_its_time_and_counters(env) -> None:
    await env.tick()
    assert env.settings_service.get_bot_setting("assistant_heartbeat_last_tick") == utc_iso(NOW)
    assert env.heartbeat.counters["ticks"] == 1 and env.heartbeat.counters["actions"] == 0


@pytest.mark.asyncio
async def test_the_log_entry_explains_what_happened(env) -> None:
    task = env.add(DUE)
    await env.tick()
    (entry,) = env.db.assistant_action_log.list_for_owner(OWNER)
    assert (entry.kind, entry.action_type, entry.outcome, entry.task_id) == (
        "heartbeat",
        "NotifyOwner",
        "executed",
        task.id,
    )
    assert entry.payload == {"kind": "due"} and len(entry.run_id) == 32  # uuid4 hex per tick


# -- decider -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("attempts", "max_attempts", "kind"),
    [
        (0, None, "due"),
        (1, None, "followup"),
        (2, None, "last"),
        (0, 1, "last"),
        (0, 2, "due"),
        (1, 2, "last"),
    ],
)
def test_rule_decider_wording_by_attempt(env, attempts, max_attempts, kind) -> None:
    fields = {"attempts": attempts}
    if max_attempts is not None:
        fields["max_attempts"] = max_attempts
    task = env.add(DUE, **fields)
    ctx = TickContext(OWNER, NOW, "run", "ru", (task,))
    assert RuleDecider(env.tasks).decide(ctx) == [NotifyOwner(kind, (task.id,))]


# -- job wiring and locales --------------------------------------------------------------


def _registered_call(application, func):
    for call in application.job_queue.run_repeating.call_args_list:
        if call.args == (func,):
            return call
    raise AssertionError(f"{func} was never registered")


def test_the_heartbeat_is_registered_every_60_seconds_with_explicit_job_kwargs() -> None:
    application = MagicMock()
    assistant_jobs.register_assistant_jobs(application)
    call = _registered_call(application, assistant_jobs.assistant_heartbeat)
    assert call.kwargs["interval"] == 60 and call.kwargs["first"] == 10
    assert call.kwargs["job_kwargs"] == {
        "max_instances": 1,
        "coalesce": True,
        "misfire_grace_time": 30,
    }


def test_the_retention_prune_is_registered_once_a_day() -> None:
    application = MagicMock()
    assistant_jobs.register_assistant_jobs(application)
    call = _registered_call(application, assistant_jobs.assistant_retention)
    assert call.kwargs["interval"] == 24 * 60 * 60
    assert call.kwargs["job_kwargs"]["max_instances"] == 1


def test_registration_survives_a_missing_job_queue() -> None:
    application = MagicMock()
    application.job_queue = None
    assistant_jobs.register_assistant_jobs(application)  # only logs a warning


@pytest.mark.asyncio
async def test_the_job_ticks_the_service_and_contains_errors(env) -> None:
    context = MagicMock()
    context.bot_data = {"assistant_heartbeat_service": env.heartbeat}
    env.add(DUE)
    await assistant_jobs.assistant_heartbeat(context)
    assert len(env.notifier.sent) == 1

    broken = MagicMock(spec=AssistantHeartbeatService)
    broken.tick = AsyncMock(side_effect=RuntimeError("boom"))
    context.bot_data = {"assistant_heartbeat_service": broken}
    await assistant_jobs.assistant_heartbeat(context)  # must not raise
    context.bot_data = {}
    await assistant_jobs.assistant_heartbeat(context)  # not configured: only logs


@pytest.mark.asyncio
async def test_the_telegram_notifier_builds_inline_buttons() -> None:
    application = MagicMock()
    application.bot.send_message = AsyncMock()
    notifier = assistant_jobs.TelegramNotifier(application)
    await notifier.send(
        OWNER, "текст", [[("Готово", "task:done:1")], [("15 мин", "task:snooze:1:15")]]
    )
    kwargs = application.bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == OWNER and kwargs["text"] == "текст"
    rows = kwargs["reply_markup"].inline_keyboard
    assert [[b.callback_data for b in row] for row in rows] == [
        ["task:done:1"],
        ["task:snooze:1:15"],
    ]
    await notifier.send(OWNER, "без кнопок", [])
    assert application.bot.send_message.await_args.kwargs["reply_markup"] is None


def test_notification_strings_exist_in_both_locales() -> None:
    locales = Path(__file__).resolve().parent.parent / "app" / "i18n" / "locales"
    ru = json.loads((locales / "ru.json").read_text(encoding="utf-8"))
    en = json.loads((locales / "en.json").read_text(encoding="utf-8"))
    keys = {k for k in ru if k.startswith("assistant.task.")}
    assert keys and keys == {k for k in en if k.startswith("assistant.task.")}


# -- end-of-day digest (WI-3.14) ---------------------------------------------------------

EVENING = local(2026, 9, 26, 20, 0)


def add_overdue(env, title, *, gave_up=False, days_ago=2, owner=OWNER):
    """An open task the digest should list: gave up, or due more than a day ago."""

    fields = {"next_check_at": None}  # keep the regular heartbeat out of these tests
    if gave_up:
        fields.update(attempts=3, gave_up_at=NOW)
    return env.add(EVENING - timedelta(days=days_ago), title, owner=owner, **fields)


def digests(env) -> list[tuple[int, str, list]]:
    return [sent for sent in env.notifier.sent if "Итоги дня" in sent[1]]


@pytest.mark.asyncio
async def test_the_evening_digest_lists_overdue_tasks_once_per_local_day(env) -> None:
    gave_up = add_overdue(env, "сдалась", gave_up=True, days_ago=0)
    old = add_overdue(env, "давно")
    env.add(EVENING - timedelta(hours=5), "свежая", next_check_at=None)  # still being followed up

    env.clock.set(EVENING - timedelta(minutes=1))
    await env.tick()
    assert digests(env) == []  # before digest time

    env.clock.set(EVENING)
    await env.tick()
    ((owner, text, buttons),) = digests(env)
    assert owner == OWNER and "не закрыто задач — 2" in text
    assert "сдалась" in text and "давно" in text and "свежая" not in text
    ids = {gave_up.id, old.id}
    assert {row[0][1] for row in buttons} == {f"task:done:{i}" for i in ids}
    assert {row[1][1] for row in buttons} == {f"task:tomorrow:{i}" for i in ids}
    assert {row[2][1] for row in buttons} == {f"task:drop:{i}" for i in ids}
    assert env.settings.get_str("assistant_last_digest_date", OWNER) == "2026-09-26"

    env.advance(minutes=30)
    await env.tick()
    assert len(digests(env)) == 1  # not repeated the same day

    env.clock.set(EVENING + timedelta(days=1))
    await env.tick()
    assert len(digests(env)) == 2  # a new local day, still overdue


@pytest.mark.asyncio
async def test_the_evening_digest_includes_a_weather_line_when_configured(env) -> None:
    """WI-3.13."""

    add_overdue(env, "давно")
    weather = MagicMock()
    weather.current_summary = AsyncMock(return_value="18°C, ясно")
    env.executor.weather_service = weather

    env.clock.set(EVENING)
    await env.tick()

    ((_, text, _),) = digests(env)
    assert "Погода сейчас: 18°C, ясно" in text
    weather.current_summary.assert_awaited_once_with("ru")


@pytest.mark.asyncio
async def test_the_evening_digest_has_no_weather_line_by_default(env) -> None:
    add_overdue(env, "давно")

    env.clock.set(EVENING)
    await env.tick()

    ((_, text, _),) = digests(env)
    assert "Погода сейчас" not in text


@pytest.mark.asyncio
async def test_a_failed_weather_lookup_never_breaks_the_digest(env) -> None:
    add_overdue(env, "давно")
    weather = MagicMock()
    weather.current_summary = AsyncMock(side_effect=RuntimeError("network down"))
    env.executor.weather_service = weather

    env.clock.set(EVENING)
    await env.tick()

    ((_, text, _),) = digests(env)
    assert "не закрыто задач" in text  # the digest still sent
    assert "Погода сейчас" not in text


@pytest.mark.asyncio
async def test_one_digest_per_day_across_restarts(env) -> None:
    add_overdue(env, "давно")
    env.clock.set(EVENING)
    await env.tick()
    fresh = AssistantHeartbeatService(  # a restarted process: state only in the database
        tasks=env.tasks,
        executor=env.executor,
        decider=RuleDecider(env.tasks),
        settings=env.settings,
        settings_service=env.settings_service,
        admin_user_ids={OWNER, SECOND},
        clock=env.clock,
    )
    await fresh.tick()
    assert len(digests(env)) == 1


@pytest.mark.asyncio
async def test_nothing_overdue_means_nothing_sent_and_no_date_written(env) -> None:
    env.add(EVENING + timedelta(days=1), "будущая")
    env.add(EVENING - timedelta(hours=5), "свежая", next_check_at=None)
    env.clock.set(EVENING)
    await env.tick()
    assert digests(env) == [] and env.settings.get_str("assistant_last_digest_date", OWNER) == ""


@pytest.mark.asyncio
async def test_the_digest_time_setting_is_respected(env) -> None:
    add_overdue(env, "давно")
    env.settings.set("assistant_digest_time", OWNER, "21:00")
    env.clock.set(EVENING)
    await env.tick()
    assert digests(env) == []
    env.clock.set(EVENING + timedelta(hours=1))
    env.settings.set("assistant_quiet_hours", OWNER, "")
    await env.tick()
    assert len(digests(env)) == 1


@pytest.mark.asyncio
async def test_no_digest_for_paused_blocked_or_disabled_owners_or_inside_quiet_hours(env) -> None:
    add_overdue(env, "давно")
    env.clock.set(EVENING)

    env.settings.set("assistant_paused_until", OWNER, utc_iso(EVENING + timedelta(hours=1)))
    await env.tick()
    env.settings.set("assistant_paused_until", OWNER, "")
    env.settings.set("assistant_auto_paused", OWNER, "1")
    await env.tick()
    env.settings.set("assistant_auto_paused", OWNER, "0")
    env.settings.set("assistant_blocked", OWNER, "1")
    await env.tick()
    env.settings.set("assistant_blocked", OWNER, "0")
    env.settings.set("assistant_heartbeat_enabled", OWNER, "0")
    await env.tick()
    env.settings.set("assistant_heartbeat_enabled", OWNER, "1")
    env.settings.set("assistant_digest_time", OWNER, "23:00")  # inside the quiet window
    env.clock.set(local(2026, 9, 26, 23, 30))
    await env.tick()
    assert digests(env) == []

    env.settings.set("assistant_quiet_hours", OWNER, "")
    await env.tick()
    assert len(digests(env)) == 1  # every skip above was about state, not about the task


@pytest.mark.asyncio
async def test_a_failed_digest_send_is_retried_and_the_date_is_written_only_after_success(
    env,
) -> None:
    add_overdue(env, "давно")
    env.clock.set(EVENING)
    env.notifier.fail = NetworkError("boom")
    await env.tick()
    assert env.settings.get_str("assistant_last_digest_date", OWNER) == ""
    assert ("NotifyOwner", "failed:network") in env.log()

    env.notifier.fail = None
    env.advance(minutes=1)
    await env.tick()
    assert len(digests(env)) == 1
    assert env.settings.get_str("assistant_last_digest_date", OWNER) == "2026-09-26"


@pytest.mark.asyncio
async def test_a_blocked_bot_during_the_digest_sets_the_flag_and_is_not_marked_sent(env) -> None:
    add_overdue(env, "давно")
    env.clock.set(EVENING)
    env.notifier.fail = Forbidden("bot was blocked by the user")
    await env.tick()
    assert env.settings.get_bool("assistant_blocked", OWNER)
    assert env.settings.get_str("assistant_last_digest_date", OWNER) == ""
    assert env.log() == [("NotifyOwner", "failed:forbidden")]


@pytest.mark.asyncio
async def test_at_most_ten_tasks_are_shown_and_the_rest_counted(env) -> None:
    for index in range(12):
        add_overdue(env, f"задача {index}", days_ago=2 + index)
    env.clock.set(EVENING)
    await env.tick()
    ((_, text, buttons),) = digests(env)
    assert "не закрыто задач — 12" in text and "…и ещё 2" in text
    assert len(buttons) == 10


@pytest.mark.asyncio
async def test_the_digest_counts_once_against_the_daily_cap(env) -> None:
    env.settings.set("assistant_daily_notification_cap", OWNER, "1")
    add_overdue(env, "давно")
    env.clock.set(EVENING)
    await env.tick()
    assert len(digests(env)) == 1 and env.log() == [("NotifyOwner", "executed")]

    fresh = env.add(EVENING - timedelta(minutes=5), "новая")
    await env.tick()  # the cap is used up: the reminder waits until tomorrow
    assert len(env.notifier.sent) == 1
    assert env.get(fresh).attempts == 0


@pytest.mark.asyncio
async def test_each_owner_gets_a_digest_of_their_own_tasks_only(env) -> None:
    add_overdue(env, "моя", owner=OWNER)
    add_overdue(env, "чужая", owner=SECOND)
    add_overdue(env, "посторонний", owner=STRANGER)
    env.clock.set(EVENING)
    await env.tick()
    by_owner = {owner: text for owner, text, _ in digests(env)}
    assert set(by_owner) == {OWNER, SECOND}
    assert "моя" in by_owner[OWNER] and "чужая" not in by_owner[OWNER]
    assert "чужая" in by_owner[SECOND] and "моя" not in by_owner[SECOND]


@pytest.mark.asyncio
async def test_the_tomorrow_button_moves_the_task_to_the_next_default_time(env) -> None:
    from app.handlers.callbacks import callback_router
    from app.services.assistant_task_capture import AssistantTaskCapture, TaskCaptureStore
    from tests.test_task_handlers import make_callback

    task = add_overdue(env, "давно", gave_up=True)
    env.clock.set(EVENING)
    context = MagicMock()
    context.bot_data = {
        "settings_service": env.settings_service,
        "admin_user_ids": {OWNER, SECOND},
        "assistant_task_service": env.tasks,
        "assistant_task_capture": AssistantTaskCapture(
            store=TaskCaptureStore(env.clock), tasks=env.tasks, settings=env.settings
        ),
    }
    # Another admin pressing the button changes nothing.
    other = make_callback(SECOND, f"task:tomorrow:{task.id}")
    await callback_router(other, context)
    assert env.get(task).gave_up_at is not None

    press = make_callback(OWNER, f"task:tomorrow:{task.id}")
    await callback_router(press, context)
    moved = env.get(task)
    assert moved.next_check_at == local(2026, 9, 27, 9, 0)  # tomorrow, default time
    assert (moved.attempts, moved.gave_up_at, moved.status) == (0, None, "open")
    assert "на завтра" in press.callback_query.edit_message_text.await_args.args[0]

    env.clock.set(local(2026, 9, 27, 9, 0))
    await env.tick()
    assert "Напоминание" in env.notifier.texts[-1]  # it comes back as a first reminder

    env.tasks.drop(OWNER, task.id)
    again = make_callback(OWNER, f"task:tomorrow:{task.id}")
    await callback_router(again, context)
    assert again.callback_query.answer.await_args.kwargs.get("show_alert") is True
