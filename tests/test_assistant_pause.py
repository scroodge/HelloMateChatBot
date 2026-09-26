"""Pause, resume, ignored streak (WI-3.11) and the "какие у меня задачи?" question (WI-3.3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.database.db import Database
from app.handlers import messages as messages_handler
from app.handlers import tasks as task_handlers
from app.handlers.callbacks import callback_router
from app.services.assistant_actions import ActionExecutor
from app.services.assistant_heartbeat_service import AssistantHeartbeatService, RuleDecider
from app.services.assistant_pause_service import AssistantPauseService, parse_pause
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_capture import AssistantTaskCapture, TaskCaptureStore
from app.services.assistant_task_service import AssistantTaskService
from app.services.assistant_time_grammar import task_list_mode
from app.services.settings_service import SettingsService
from tests.test_assistant_heartbeat import FakeNotifier
from tests.test_assistant_tasks import FakeClock, FakeProfiles
from tests.test_task_handlers import make_callback, make_update, reply_of

OWNER = 100000001
SECOND = 100000002
STRANGER = 100000009
MINSK = ZoneInfo("Europe/Minsk")


def local(y, mo, d, h, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=MINSK).astimezone(UTC)


NOW = local(2026, 9, 26, 14, 0)
DUE = local(2026, 9, 26, 13, 0)


# -- /pause grammar ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("30m", NOW + timedelta(minutes=30)),
        ("2h", NOW + timedelta(hours=2)),
        ("1d", NOW + timedelta(days=1)),
        ("2H", NOW + timedelta(hours=2)),
        ("30 m", NOW + timedelta(minutes=30)),
        ("30d", NOW + timedelta(days=30)),
        ("until 22:00", local(2026, 9, 26, 22, 0)),
        ("until 9:30", local(2026, 9, 27, 9, 30)),  # already past today: tomorrow
        ("until 14:00", local(2026, 9, 27, 14, 0)),  # exactly now: tomorrow
        ("UNTIL 22:00", local(2026, 9, 26, 22, 0)),
    ],
)
def test_parse_pause_accepts(text, expected) -> None:
    assert parse_pause(text, NOW, MINSK) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "banana",
        "5",
        "-5m",
        "0m",
        "0d",
        "31d",
        "721h",
        "until",
        "until 25:00",
        "until 9:75",
        "2 hours",
        "1w",
    ],
)
def test_parse_pause_rejects(text) -> None:
    assert parse_pause(text, NOW, MINSK) is None


# -- environment -------------------------------------------------------------------------


@dataclass
class Env:
    db: Database
    tasks: AssistantTaskService
    clock: FakeClock
    notifier: FakeNotifier
    pause: AssistantPauseService
    heartbeat: AssistantHeartbeatService
    settings: AssistantSettings
    context: MagicMock
    capture: AssistantTaskCapture

    def add(self, due, title="задача", owner=OWNER, **fields):
        task = self.tasks.create(owner, title, due, False, None, "command")
        if fields:
            self.db.assistant_tasks.update_where(task.id, {}, fields, now=self.clock.now())
        return self.db.assistant_tasks.get(task.id)

    def get(self, task):
        return self.db.assistant_tasks.get(task.id)

    def advance(self, **delta) -> None:
        self.clock.set(self.clock.now() + timedelta(**delta))


@pytest.fixture()
def env(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'pause.db'}") as db:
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
        )
        notifier = FakeNotifier()
        pause = AssistantPauseService(
            settings=settings,
            settings_service=settings_service,
            tasks=tasks,
            notifier=notifier,
            clock=clock,
        )
        executor = ActionExecutor(
            tasks=tasks,
            action_log=db.assistant_action_log,
            notifier=notifier,
            settings=settings,
            clock=clock,
            on_followup_sent=pause.on_followup_sent,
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
        capture = AssistantTaskCapture(
            store=TaskCaptureStore(clock), tasks=tasks, settings=settings
        )
        context = MagicMock()
        context.bot_data = {
            "settings_service": settings_service,
            "admin_user_ids": {OWNER, SECOND},
            "assistant_task_service": tasks,
            "assistant_task_capture": capture,
            "assistant_pause_service": pause,
        }
        yield Env(db, tasks, clock, notifier, pause, heartbeat, settings, context, capture)


# -- the pause service -------------------------------------------------------------------


def test_pause_stores_the_end_and_resume_clears_everything(env) -> None:
    until = env.pause.pause(OWNER, "2h")
    assert until == NOW + timedelta(hours=2) and env.pause.paused_until(OWNER) == until
    env.settings.set("assistant_auto_paused", OWNER, "1")
    env.settings.set("assistant_ignored_streak", OWNER, "2")
    env.pause.resume(OWNER)
    assert env.pause.paused_until(OWNER) is None and not env.pause.auto_paused(OWNER)
    assert env.settings.get_int("assistant_ignored_streak", OWNER) == 0


def test_an_invalid_pause_changes_nothing(env) -> None:
    assert env.pause.pause(OWNER, "banana") is None
    assert env.pause.paused_until(OWNER) is None


def test_an_expired_pause_reads_as_not_paused(env) -> None:
    env.pause.pause(OWNER, "10m")
    env.advance(minutes=11)
    assert env.pause.paused_until(OWNER) is None


def test_the_streak_is_per_owner_and_reset_only_touches_that_owner(env) -> None:
    env.settings.set("assistant_ignored_streak", SECOND, "2")
    env.pause.register_followup(OWNER)
    env.pause.reset(OWNER)
    assert env.settings.get_int("assistant_ignored_streak", OWNER) == 0
    assert env.settings.get_int("assistant_ignored_streak", SECOND) == 2


def test_the_third_ignored_followup_triggers_the_auto_pause_once(env) -> None:
    assert [env.pause.register_followup(OWNER) for _ in range(4)] == [False, False, True, False]
    assert env.pause.auto_paused(OWNER)
    env.pause.reset(OWNER)
    assert not env.pause.auto_paused(OWNER)
    assert env.pause.register_followup(OWNER) is False  # counting starts over


@pytest.mark.asyncio
async def test_the_auto_pause_message_is_sent_once_and_survives_a_send_failure(env) -> None:
    env.settings.set("assistant_pause_after_ignored", OWNER, "1")
    await env.pause.on_followup_sent(OWNER)
    await env.pause.on_followup_sent(OWNER)  # already paused: no second message
    assert len(env.notifier.sent) == 1 and "на паузу" in env.notifier.texts[0]

    env.pause.reset(OWNER)
    env.notifier.fail = RuntimeError("network down")
    await env.pause.on_followup_sent(OWNER)  # must not raise
    assert env.pause.auto_paused(OWNER)


# -- heartbeat integration ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_ignored_followups_pause_the_owner_across_tasks_not_per_task(env) -> None:
    env.settings.set("assistant_pause_after_ignored", OWNER, "2")
    first = env.add(DUE, "первая")
    second = env.add(DUE, "вторая")
    await env.heartbeat.tick()  # two first reminders: nothing ignored yet
    assert len(env.notifier.sent) == 2 and not env.pause.auto_paused(OWNER)

    env.advance(minutes=30)
    await env.heartbeat.tick()  # two follow-ups, both ignored: the streak reaches 2
    assert env.pause.auto_paused(OWNER)
    notices = [text for text in env.notifier.texts if "на паузу" in text]
    assert len(notices) == 1  # one message on auto-pause
    sent = len(env.notifier.sent)

    env.advance(hours=3)
    await env.heartbeat.tick()  # paused: no pushes at all
    assert len(env.notifier.sent) == sent
    assert env.get(first).attempts == 2 and env.get(second).attempts == 2


@pytest.mark.asyncio
async def test_a_manual_pause_stops_pushes_but_tasks_still_list(env) -> None:
    env.add(DUE, "видимая задача")
    update = make_update(OWNER, "/pause 2h")
    await task_handlers.pause_command(update, env.context)
    assert "пауз" in reply_of(update)[0]

    await env.heartbeat.tick()
    assert env.notifier.sent == []  # paused: nothing pushed

    listing = make_update(OWNER, "/tasks")
    await task_handlers.tasks_command(listing, env.context)
    assert "видимая задача" in reply_of(listing)[0]  # /tasks still lists everything


@pytest.mark.asyncio
async def test_a_digest_of_followups_counts_as_one_ignored_message(env) -> None:
    env.settings.set("assistant_pause_after_ignored", OWNER, "3")
    for m in range(8):
        env.add(local(2026, 9, 26, 12, m), f"задача {m}", attempts=1)
    await env.heartbeat.tick()
    assert env.settings.get_int("assistant_ignored_streak", OWNER) == 1  # not 8
    assert not env.pause.auto_paused(OWNER)


# -- /pause and /resume commands ---------------------------------------------------------


@pytest.mark.asyncio
async def test_pause_command_variants(env) -> None:
    update = make_update(OWNER, "/pause 30m")
    await task_handlers.pause_command(update, env.context)
    assert env.pause.paused_until(OWNER) == NOW + timedelta(minutes=30)
    assert "14:30" in reply_of(update)[0]

    status = make_update(OWNER, "/pause")
    await task_handlers.pause_command(status, env.context)
    assert "Пауза до" in reply_of(status)[0]

    update = make_update(OWNER, "/pause until 21:00")
    await task_handlers.pause_command(update, env.context)
    assert env.pause.paused_until(OWNER) == local(2026, 9, 26, 21, 0)

    for bad in ("/pause banana", "/pause 31d", "/pause until 25:00"):
        update = make_update(OWNER, bad)
        await task_handlers.pause_command(update, env.context)
        assert "/pause 30m" in reply_of(update)[0]  # the help text
    assert env.pause.paused_until(OWNER) == local(2026, 9, 26, 21, 0)  # bad input changed nothing


@pytest.mark.asyncio
async def test_pause_status_without_a_pause_shows_help_and_shows_auto_pause(env) -> None:
    update = make_update(OWNER, "/pause")
    await task_handlers.pause_command(update, env.context)
    assert "/pause 30m" in reply_of(update)[0]
    env.settings.set("assistant_auto_paused", OWNER, "1")
    update = make_update(OWNER, "/pause")
    await task_handlers.pause_command(update, env.context)
    assert "сама" in reply_of(update)[0]


@pytest.mark.asyncio
async def test_resume_lifts_both_pauses_and_lists_overdue_tasks(env) -> None:
    env.add(DUE, "просроченная")
    env.add(local(2026, 9, 27, 10, 0), "завтрашняя")
    env.pause.pause(OWNER, "1d")
    env.settings.set("assistant_auto_paused", OWNER, "1")
    update = make_update(OWNER, "/resume")
    await task_handlers.resume_command(update, env.context)
    text = reply_of(update)[0]
    assert "возобновлены" in text and "просроченная" in text and "завтрашняя" not in text
    assert env.pause.paused_until(OWNER) is None and not env.pause.auto_paused(OWNER)

    await env.heartbeat.tick()
    assert len(env.notifier.sent) == 1  # reminders flow again


@pytest.mark.asyncio
async def test_resume_with_nothing_overdue(env) -> None:
    update = make_update(OWNER, "/resume")
    await task_handlers.resume_command(update, env.context)
    assert "Просроченных задач нет" in reply_of(update)[0]


@pytest.mark.asyncio
async def test_pause_commands_are_owner_only_and_ignore_business_updates(env) -> None:
    commands = (
        (task_handlers.pause_command, "/pause 1h"),
        (task_handlers.resume_command, "/resume"),
    )
    for handler, text in commands:
        stranger = make_update(STRANGER, text)
        await handler(stranger, env.context)
        assert env.pause.paused_until(STRANGER) is None
        business = make_update(OWNER, text)
        business.effective_message.business_connection_id = "connection"
        await handler(business, env.context)
        business.effective_message.reply_text.assert_not_awaited()
    assert env.pause.paused_until(OWNER) is None


@pytest.mark.asyncio
async def test_pause_is_per_owner(env) -> None:
    await task_handlers.pause_command(make_update(OWNER, "/pause 2h"), env.context)
    env.add(DUE, "чужая", owner=SECOND)
    await env.heartbeat.tick()
    assert [owner for owner, _, _ in env.notifier.sent] == [SECOND]


# -- interactions reset the streak -------------------------------------------------------


def _ignored(env) -> None:
    env.settings.set("assistant_ignored_streak", OWNER, "2")
    env.settings.set("assistant_auto_paused", OWNER, "1")


def _is_reset(env) -> bool:
    streak = env.settings.get_int("assistant_ignored_streak", OWNER)
    return streak == 0 and not env.pause.auto_paused(OWNER)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "/tasks",
        "/task add завтра в 10 позвонить",
        "напомни завтра в 10 позвонить",
        "какие у меня задачи?",
    ],
)
async def test_task_commands_and_phrases_reset_the_streak(env, text) -> None:
    _ignored(env)
    update = make_update(OWNER, text)
    if text.startswith("/tasks"):
        await task_handlers.tasks_command(update, env.context)
    elif text.startswith("/task"):
        await task_handlers.task_command(update, env.context)
    else:
        with patch.object(messages_handler, "handle_incoming_text", new=AsyncMock()):
            await messages_handler.private_text_message(update, env.context)
    assert _is_reset(env)


@pytest.mark.asyncio
async def test_a_task_button_resets_the_streak(env) -> None:
    task = env.add(DUE)
    _ignored(env)
    await callback_router(make_callback(OWNER, f"task:snooze:{task.id}:15"), env.context)
    assert _is_reset(env)
    assert env.get(task).next_check_at == NOW + timedelta(minutes=15)  # the 15 min button


@pytest.mark.asyncio
async def test_another_owners_activity_does_not_reset_this_owners_streak(env) -> None:
    _ignored(env)
    await task_handlers.tasks_command(make_update(SECOND, "/tasks"), env.context)
    assert not _is_reset(env)


# -- "какие у меня задачи?" --------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "mode"),
    [
        ("какие у меня задачи?", ""),
        ("Какие у меня есть задачи", ""),
        ("мои задачи", ""),
        ("Мои задачи на сегодня", "today"),
        ("покажи мои задачи!", ""),
        ("список задач", ""),
        ("what are my tasks?", ""),
        ("show me my tasks", ""),
        ("list tasks today", "today"),
        ("какие у меня задачи по математике в школе", None),
        ("у меня много задач", None),
        ("расскажи про мои задачи", None),
        ("задачи", None),
        ("", None),
    ],
)
def test_task_list_mode(text, mode) -> None:
    assert task_list_mode(text) == mode


async def route(env, update):
    with patch.object(messages_handler, "handle_incoming_text", new=AsyncMock()) as pipeline:
        await messages_handler.private_text_message(update, env.context)
    return pipeline


@pytest.mark.asyncio
async def test_the_question_is_answered_from_the_database_not_by_the_contact_pipeline(env) -> None:
    env.add(local(2026, 9, 27, 9, 0), "отвезти Варю на анализы")
    update = make_update(OWNER, "какие у меня задачи?")
    pipeline = await route(env, update)
    pipeline.assert_not_awaited()
    text = reply_of(update)[0]
    assert "отвезти Варю на анализы" in text and "воскресенье, 27 сентября, 09:00" in text


@pytest.mark.asyncio
async def test_the_question_with_no_tasks_and_the_today_variant(env) -> None:
    empty = make_update(OWNER, "какие у меня задачи?")
    await route(env, empty)
    assert "Открытых задач нет" in reply_of(empty)[0]

    env.add(local(2026, 9, 26, 20, 0), "сегодняшняя")
    env.add(local(2026, 9, 27, 20, 0), "завтрашняя")
    today = make_update(OWNER, "мои задачи на сегодня")
    await route(env, today)
    assert "сегодняшняя" in reply_of(today)[0] and "завтрашняя" not in reply_of(today)[0]


@pytest.mark.asyncio
async def test_the_question_is_per_owner_and_ignores_strangers_and_the_switch(env) -> None:
    env.add(DUE, "моя", owner=OWNER)
    env.add(DUE, "чужая", owner=SECOND)
    mine = make_update(OWNER, "какие у меня задачи?")
    await route(env, mine)
    assert "моя" in reply_of(mine)[0] and "чужая" not in reply_of(mine)[0]

    stranger = make_update(STRANGER, "какие у меня задачи?")
    assert (await route(env, stranger)).await_count == 1  # ordinary contact text
    stranger.effective_message.reply_text.assert_not_awaited()

    env.capture.settings.set("assistant_task_triggers_enabled", OWNER, "0")
    switched_off = make_update(OWNER, "какие у меня задачи?")
    assert (await route(env, switched_off)).await_count == 1  # back to today's routing


@pytest.mark.asyncio
async def test_a_longer_sentence_about_tasks_still_goes_where_it_went_before(env) -> None:
    update = make_update(OWNER, "какие у меня задачи по математике в школе")
    pipeline = await route(env, update)
    pipeline.assert_awaited_once()
    update.effective_message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_snooze_buttons_from_a_reminder_message_work_end_to_end(env) -> None:
    task = env.add(DUE, "позвонить")
    await env.heartbeat.tick()
    (_, _, buttons) = env.notifier.sent[0]
    snooze_180 = next(data for row in buttons for _, data in row if data.endswith(":180"))
    await callback_router(make_callback(OWNER, snooze_180), env.context)
    assert env.get(task).next_check_at == env.clock.now() + timedelta(hours=3)
    assert env.get(task).attempts == 0  # snoozing restarts the follow-ups
