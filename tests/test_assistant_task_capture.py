"""Capture dialog tests (WI-3.2): drafts, questions, confirmation, expiry, owner isolation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.database.db import Database
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_capture import (
    ASK_TITLE_TOO_LONG,
    DRAFT_TTL,
    MAX_DRAFTS_PER_OWNER,
    PENDING_TTL,
    AssistantTaskCapture,
    TaskCaptureStore,
)
from app.services.assistant_task_service import AssistantTaskService
from app.services.assistant_time_grammar import ASK_VAGUE, ASK_WHEN
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock, FakeProfiles

OWNER = 100000001
OTHER = 100000002
MINSK = ZoneInfo("Europe/Minsk")


def local(y, mo, d, h, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=MINSK).astimezone(UTC)


@pytest.fixture()
def env(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'capture.db'}") as db:
        settings = AssistantSettings(
            SettingsService(db.settings, default_language="ru", default_greeting_hour=9)
        )
        clock = FakeClock(local(2026, 9, 26, 14, 0))  # Saturday 14:00 Minsk
        tasks = AssistantTaskService(
            repository=db.assistant_tasks,
            settings=settings,
            profile_service=FakeProfiles(),
            clock=clock,
        )
        capture = AssistantTaskCapture(
            store=TaskCaptureStore(clock), tasks=tasks, settings=settings
        )
        yield capture, tasks, clock


def test_a_clear_phrase_becomes_a_draft_and_nothing_is_stored_until_confirmed(env) -> None:
    capture, tasks, _ = env
    view = capture.start(OWNER, "позвонить маме завтра в 18:00", "command")
    assert view.kind == "confirm"
    assert (view.draft.title, view.draft.due) == ("позвонить маме", local(2026, 9, 27, 18, 0))
    assert tasks.list_tasks(OWNER, include_closed=True) == []  # not stored yet

    task = capture.confirm(OWNER, view.draft.draft_id)
    assert (task.title, task.due_at, task.source) == (
        "позвонить маме",
        local(2026, 9, 27, 18, 0),
        "command",
    )
    assert task.next_check_at == task.due_at
    assert capture.confirm(OWNER, view.draft.draft_id) is None  # a draft is single-use


def test_a_passed_time_today_is_flagged_as_moved_to_tomorrow(env) -> None:
    capture, _, clock = env
    clock.set(local(2026, 9, 26, 19, 0))
    view = capture.start(OWNER, "в 18 позвонить", "command")
    assert view.kind == "confirm" and view.rolled_to_tomorrow
    assert view.draft.due == local(2026, 9, 27, 18, 0)


def test_no_time_asks_when_then_the_answer_completes_the_draft(env) -> None:
    capture, tasks, _ = env
    view = capture.start(OWNER, "купить хлеб", "command")
    assert (view.kind, view.reason) == ("ask_when", ASK_WHEN)
    assert capture.has_pending(OWNER)

    view = capture.reply(OWNER, "завтра в 9")
    assert view.kind == "confirm"
    assert (view.draft.title, view.draft.due) == ("купить хлеб", local(2026, 9, 27, 9, 0))
    assert not capture.has_pending(OWNER)
    assert tasks.list_tasks(OWNER) == []


def test_an_unreadable_answer_asks_again_with_the_reason(env) -> None:
    capture, _, _ = env
    capture.start(OWNER, "купить хлеб", "command")
    view = capture.reply(OWNER, "в конце месяца")
    assert (view.kind, view.reason) == ("ask_when", ASK_VAGUE)
    assert capture.has_pending(OWNER)  # still waiting


def test_a_time_without_a_title_asks_for_the_title(env) -> None:
    capture, _, _ = env
    view = capture.start(OWNER, "завтра в 10", "command")
    assert view.kind == "ask_title" and view.draft.due == local(2026, 9, 27, 10, 0)
    view = capture.reply(OWNER, "позвонить в банк")
    assert view.kind == "confirm" and view.draft.title == "позвонить в банк"


def test_a_title_over_200_characters_is_asked_again(env) -> None:
    capture, _, _ = env
    capture.start(OWNER, "завтра в 10", "command")
    view = capture.reply(OWNER, "x" * 201)
    assert (view.kind, view.reason) == ("ask_title", ASK_TITLE_TOO_LONG)


def test_no_due_button_keeps_the_task_untimed(env) -> None:
    capture, _, _ = env
    view = capture.start(OWNER, "купить хлеб", "command")
    view = capture.no_due(OWNER, view.draft.draft_id)
    assert view.kind == "confirm" and view.draft.due is None
    task = capture.confirm(OWNER, view.draft.draft_id)
    assert task.due_at is None and task.next_check_at is None


def test_edit_replaces_the_draft_from_the_next_message(env) -> None:
    capture, _, _ = env
    draft = capture.start(OWNER, "позвонить маме завтра в 18:00", "command").draft
    assert capture.edit(OWNER, draft.draft_id).kind == "ask_when"

    view = capture.reply(OWNER, "послезавтра в 20:00 написать Ане")
    assert (view.draft.title, view.draft.due) == ("написать Ане", local(2026, 9, 28, 20, 0))

    capture.edit(OWNER, draft.draft_id)
    assert capture.reply(OWNER, "в 21:30").draft.title == "написать Ане"  # time only: title stays

    capture.edit(OWNER, draft.draft_id)
    view = capture.reply(OWNER, "Позвонить Ане")  # no time: text is the new title
    assert view.draft.title == "Позвонить Ане"
    # A time-only reply changes the time and keeps the draft's day (28 September).
    assert view.draft.due == local(2026, 9, 28, 21, 30)


def test_drafts_expire_after_ten_minutes_and_questions_after_five(env) -> None:
    capture, _, clock = env
    view = capture.start(OWNER, "купить хлеб", "command")
    clock.set(clock.now() + PENDING_TTL + timedelta(seconds=1))
    assert not capture.has_pending(OWNER)
    assert capture.reply(OWNER, "завтра").kind == "nothing_pending"

    confirmed = capture.start(OWNER, "позвонить завтра в 10", "command")
    clock.set(clock.now() + DRAFT_TTL + timedelta(seconds=1))
    assert capture.confirm(OWNER, confirmed.draft.draft_id) is None
    assert capture.confirm(OWNER, view.draft.draft_id) is None


def test_a_pending_question_over_an_expired_draft_reports_expiry(env) -> None:
    capture, _, clock = env
    capture.start(OWNER, "купить хлеб", "command")
    capture.store.get_pending(OWNER)
    # Keep the pending question alive but let the draft lapse (a restart-like inconsistency).
    draft = next(iter(capture.store._drafts[OWNER].values()))
    capture.store.discard_draft(OWNER, draft.draft_id)
    assert capture.reply(OWNER, "завтра").kind == "expired"
    assert not capture.has_pending(OWNER)


def test_at_most_twenty_drafts_per_owner_the_oldest_is_dropped(env) -> None:
    capture, _, clock = env
    first = capture.start(OWNER, "завтра в 10 задача 0", "command").draft
    for index in range(1, MAX_DRAFTS_PER_OWNER):
        clock.set(clock.now() + timedelta(seconds=1))
        capture.start(OWNER, f"завтра в 10 задача {index}", "command")
    assert capture.store.get_draft(OWNER, first.draft_id) is not None
    clock.set(clock.now() + timedelta(seconds=1))
    capture.start(OWNER, "завтра в 10 задача 20", "command")
    assert capture.store.get_draft(OWNER, first.draft_id) is None
    assert len(capture.store._drafts[OWNER]) == MAX_DRAFTS_PER_OWNER


def test_drafts_and_questions_are_private_to_their_owner(env) -> None:
    capture, tasks, _ = env
    draft = capture.start(OWNER, "позвонить завтра в 10", "command").draft
    assert capture.confirm(OTHER, draft.draft_id) is None
    assert capture.edit(OTHER, draft.draft_id).kind == "expired"
    assert capture.no_due(OTHER, draft.draft_id).kind == "expired"
    assert capture.cancel(OTHER, draft.draft_id) is False
    assert capture.store.get_draft(OWNER, draft.draft_id) is not None
    assert capture.reply(OTHER, "завтра").kind == "nothing_pending"
    assert tasks.list_tasks(OTHER) == []


def test_cancel_drops_the_pending_question_and_its_draft(env) -> None:
    capture, _, _ = env
    draft = capture.start(OWNER, "купить хлеб", "command").draft
    assert capture.cancel(OWNER) is True
    assert not capture.has_pending(OWNER)
    assert capture.store.get_draft(OWNER, draft.draft_id) is None
    assert capture.cancel(OWNER) is False  # nothing left


def test_format_due_uses_the_owner_zone(env) -> None:
    capture, _, _ = env
    assert capture.format_due(OWNER, local(2026, 10, 2, 10, 0), "ru") == "пятница, 2 октября, 10:00"


def test_a_time_only_answer_keeps_the_day_of_the_draft(env) -> None:
    """Regression: "нет время 12" after "28 сентября ... в 1200" used to replace the title."""

    capture, _, _ = env
    view = capture.start(OWNER, "28 сентября позвонить маме в 1200", "command")
    assert (view.draft.title, view.draft.due) == ("позвонить маме", local(2026, 9, 28, 12, 0))

    capture.edit(OWNER, view.draft.draft_id)
    view = capture.reply(OWNER, "нет время 15")
    assert view.kind == "confirm"
    assert (view.draft.title, view.draft.due) == ("позвонить маме", local(2026, 9, 28, 15, 0))

    capture.edit(OWNER, view.draft.draft_id)
    assert capture.reply(OWNER, "12").draft.due == local(
        2026, 9, 28, 12, 0
    )  # a bare number is an hour
    capture.edit(OWNER, view.draft.draft_id)
    assert capture.reply(OWNER, "Нет, в 18:45").draft.due == local(2026, 9, 28, 18, 45)


def test_a_time_only_answer_that_is_already_past_on_the_kept_day_asks_again(env) -> None:
    capture, _, clock = env
    view = capture.start(OWNER, "сегодня в 20:00 позвонить", "command")
    capture.edit(OWNER, view.draft.draft_id)
    reply = capture.reply(OWNER, "в 9")  # 09:00 today is gone (it is 14:00)
    assert reply.kind == "ask_when" and reply.reason == "past"
    assert view.draft.due == local(2026, 9, 26, 20, 0)  # the draft itself is unchanged


def test_a_bare_hour_answers_the_when_question(env) -> None:
    capture, _, _ = env
    capture.start(OWNER, "купить хлеб", "command")
    assert capture.reply(OWNER, "18").draft.due == local(2026, 9, 26, 18, 0)


# -- recurring tasks through the dialog --------------------------------------------------


def test_a_recurring_phrase_becomes_a_recurring_draft_and_task(env) -> None:
    capture, tasks, _ = env
    view = capture.start(OWNER, "каждую пятницу в 18 отчёт", "command")
    assert view.kind == "confirm" and view.draft.recurrence == "weekly:FRI"
    assert view.draft.due == local(2026, 10, 2, 18, 0)

    task = capture.confirm(OWNER, view.draft.draft_id)
    assert (task.recurrence, task.due_at) == ("weekly:FRI", local(2026, 10, 2, 18, 0))
    assert task.next_check_at == task.due_at


def test_a_one_off_phrase_stays_one_off(env) -> None:
    capture, _, _ = env
    view = capture.start(OWNER, "завтра в 18 отчёт", "command")
    assert view.draft.recurrence is None
    assert capture.confirm(OWNER, view.draft.draft_id).recurrence is None


def test_editing_a_series_keeps_it_for_a_bare_time_and_drops_it_for_a_new_day(env) -> None:
    capture, _, _ = env
    draft = capture.start(OWNER, "каждый день в 9 зарядка", "command").draft
    assert draft.recurrence == "daily"

    capture.edit(OWNER, draft.draft_id)
    view = capture.reply(OWNER, "в 20:00")  # only the time changes; still a daily series
    assert view.draft.recurrence == "daily" and view.draft.due == local(2026, 9, 27, 20, 0)

    capture.edit(OWNER, draft.draft_id)
    view = capture.reply(OWNER, "по будням в 7 зарядка")  # a new series replaces it
    assert view.draft.recurrence == "weekdays"

    capture.edit(OWNER, draft.draft_id)
    view = capture.reply(OWNER, "завтра в 10 зарядка")  # a named day makes it a one-off task
    assert view.draft.recurrence is None


def test_a_series_without_a_title_asks_for_it_and_keeps_the_rule(env) -> None:
    capture, _, _ = env
    view = capture.start(OWNER, "каждый день в 9", "command")
    assert view.kind == "ask_title" and view.draft.recurrence == "daily"
    assert capture.reply(OWNER, "зарядка").draft.recurrence == "daily"
