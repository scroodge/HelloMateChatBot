"""Handler tests for /task, /tasks, /cancel, task buttons and pending replies (WI-3.2)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.database.db import Database
from app.handlers import messages as messages_handler
from app.handlers import tasks as task_handlers
from app.handlers.callbacks import callback_router
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_capture import AssistantTaskCapture, TaskCaptureStore
from app.services.assistant_task_service import AssistantTaskService
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock, FakeProfiles

OWNER = 100000001
SECOND_ADMIN = 100000002
STRANGER = 100000009
MINSK = ZoneInfo("Europe/Minsk")
LOCALES = Path(__file__).resolve().parent.parent / "app" / "i18n" / "locales"


def local(y, mo, d, h, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=MINSK).astimezone(UTC)


def make_update(user_id: int, text: str):
    update = MagicMock()
    update.business_message = None
    update.edited_business_message = None
    update.callback_query = None
    update.effective_chat.type = "private"
    update.effective_user.id = user_id
    update.effective_user.full_name = "Тестовый"
    update.effective_message.text = text
    update.effective_message.business_connection_id = None
    update.effective_message.reply_text = AsyncMock()
    return update


def make_callback(user_id: int, data: str):
    update = MagicMock()
    update.callback_query.from_user.id = user_id
    update.callback_query.data = data
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    update.effective_user.id = user_id
    return update


@pytest.fixture()
def env(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'handlers.db'}") as db:
        settings_service = SettingsService(
            db.settings, default_language="ru", default_greeting_hour=9
        )
        settings = AssistantSettings(settings_service)
        clock = FakeClock(local(2026, 9, 26, 14, 0))
        tasks = AssistantTaskService(
            repository=db.assistant_tasks,
            settings=settings,
            profile_service=FakeProfiles(),
            clock=clock,
            runs=db.assistant_task_runs,
        )
        capture = AssistantTaskCapture(
            store=TaskCaptureStore(clock), tasks=tasks, settings=settings
        )
        context = MagicMock()
        context.bot_data = {
            "settings_service": settings_service,
            "admin_user_ids": {OWNER, SECOND_ADMIN},
            "assistant_task_service": tasks,
            "assistant_task_capture": capture,
        }
        yield context, tasks, capture, clock


def reply_of(update) -> tuple[str, object]:
    call = update.effective_message.reply_text.await_args
    return call.args[0], call.kwargs.get("reply_markup")


def callback_data(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


async def add_task(context, user_id=OWNER, text="/task add завтра в 18:00 позвонить маме"):
    """Run /task add and press [Создать]; return the created task's id."""

    update = make_update(user_id, text)
    await task_handlers.task_command(update, context)
    _, markup = reply_of(update)
    ok = next(data for data in callback_data(markup) if data.startswith("task:ok:"))
    press = make_callback(user_id, ok)
    await callback_router(press, context)
    return int(
        re.search(r"#(\d+)", press.callback_query.edit_message_text.await_args.args[0]).group(1)
    )


# -- /task add and confirmation ------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_add_shows_a_draft_with_the_resolved_time_and_three_buttons(env) -> None:
    context, tasks, _, _ = env
    update = make_update(OWNER, "/task add завтра в 18:00 позвонить маме")
    await task_handlers.task_command(update, context)

    text, markup = reply_of(update)
    assert "позвонить маме" in text and "воскресенье, 27 сентября, 18:00" in text
    data = callback_data(markup)
    assert [d.split(":")[1] for d in data] == ["ok", "edit", "no"]
    assert all(len(d.encode()) < 64 for d in data)
    assert tasks.list_tasks(OWNER) == []  # nothing stored before confirmation


@pytest.mark.asyncio
async def test_pressing_create_stores_the_task_and_offers_task_buttons(env) -> None:
    context, tasks, _, _ = env
    task_id = await add_task(context)
    task = tasks.get(OWNER, task_id)
    assert task.title == "позвонить маме" and task.due_at == local(2026, 9, 27, 18, 0)


@pytest.mark.asyncio
async def test_task_without_time_asks_when_and_the_next_message_is_the_answer(env) -> None:
    context, tasks, _, _ = env
    update = make_update(OWNER, "/task add купить хлеб")
    await task_handlers.task_command(update, context)
    text, markup = reply_of(update)
    assert "Когда напомнить" in text
    assert [d.split(":")[1] for d in callback_data(markup)] == ["nodue", "no"]

    answer = make_update(OWNER, "завтра в 9")
    assert await task_handlers.consume_pending_input(answer, context) is True
    text, _ = reply_of(answer)
    assert "купить хлеб" in text and "9:00".replace("9", "09") in text


@pytest.mark.asyncio
async def test_help_and_bad_usage(env) -> None:
    context, _, _, _ = env
    for text, expected in (
        ("/task", "/task add"),
        ("/task add", "/task add"),
        ("/task fly 3", "/task"),
    ):
        update = make_update(OWNER, text)
        await task_handlers.task_command(update, context)
        assert expected in reply_of(update)[0]


# -- who may use it ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_non_admin_cannot_create_tasks(env) -> None:
    context, tasks, capture, _ = env
    update = make_update(STRANGER, "/task add завтра в 18:00 позвонить")
    await task_handlers.task_command(update, context)
    assert tasks.list_tasks(STRANGER) == [] and not capture.has_pending(STRANGER)
    assert "позвонить" not in reply_of(update)[0]  # the refusal, not a draft


@pytest.mark.asyncio
async def test_business_updates_are_ignored(env) -> None:
    context, _, _, _ = env
    update = make_update(OWNER, "/task add завтра в 18:00 позвонить")
    update.effective_message.business_connection_id = "connection"
    await task_handlers.task_command(update, context)
    await task_handlers.tasks_command(update, context)
    update.effective_message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_services_answer_politely(env) -> None:
    context, _, _, _ = env
    context.bot_data.pop("assistant_task_service")
    update = make_update(OWNER, "/task add завтра в 18:00 позвонить")
    await task_handlers.task_command(update, context)
    assert "не сконфигурированы" in reply_of(update)[0]


# -- commands on existing tasks ------------------------------------------------------------


@pytest.mark.asyncio
async def test_done_drop_snooze_and_edit_commands(env) -> None:
    context, tasks, _, clock = env
    first = await add_task(context)
    second = await add_task(context, text="/task add завтра в 19:00 купить хлеб")
    third = await add_task(context, text="/task add завтра в 20:00 написать Ане")
    fourth = await add_task(context, text="/task add завтра в 21:00 оплатить счёт")

    update = make_update(OWNER, f"/task done {first}")
    await task_handlers.task_command(update, context)
    assert tasks.get(OWNER, first).status == "done" and "Выполнено" in reply_of(update)[0]

    update = make_update(OWNER, f"/task drop #{second}")
    await task_handlers.task_command(update, context)
    assert tasks.get(OWNER, second).status == "dropped"

    update = make_update(OWNER, f"/task snooze {third} 2h")
    await task_handlers.task_command(update, context)
    assert tasks.get(OWNER, third).next_check_at == clock.now() + timedelta(hours=2)

    update = make_update(OWNER, f"/task snooze {third}")  # default: 1 hour
    await task_handlers.task_command(update, context)
    assert tasks.get(OWNER, third).next_check_at == clock.now() + timedelta(hours=1)

    update = make_update(OWNER, f"/task edit {fourth} в пятницу в 10")
    await task_handlers.task_command(update, context)
    assert tasks.get(OWNER, fourth).due_at == local(2026, 10, 2, 10, 0)

    update = make_update(OWNER, f"/task edit {fourth} когда-нибудь")
    await task_handlers.task_command(update, context)
    assert "не нашёл время" in reply_of(update)[0].lower()

    update = make_update(OWNER, f"/task done {first}")  # already done
    await task_handlers.task_command(update, context)
    assert "Уже изменено" in reply_of(update)[0]

    update = make_update(OWNER, "/task done 9999")
    await task_handlers.task_command(update, context)
    assert "не найдена" in reply_of(update)[0]


@pytest.mark.asyncio
async def test_an_admin_cannot_touch_another_admins_task_by_command(env) -> None:
    context, tasks, _, _ = env
    task_id = await add_task(context)
    for sub in ("done", "drop", "snooze", "edit"):
        update = make_update(SECOND_ADMIN, f"/task {sub} {task_id} завтра в 10")
        await task_handlers.task_command(update, context)
        assert "не найдена" in reply_of(update)[0]
    assert tasks.get(OWNER, task_id).status == "open"
    assert tasks.get(OWNER, task_id).due_at == local(2026, 9, 27, 18, 0)


@pytest.mark.asyncio
async def test_tasks_list_modes(env) -> None:
    context, tasks, _, clock = env
    await add_task(context, text="/task add сегодня в 20:00 сегодняшняя")
    await add_task(context, text="/task add завтра в 10:00 завтрашняя")
    untimed = make_update(OWNER, "/task add без срока")
    await task_handlers.task_command(untimed, context)
    await task_handlers.consume_pending_input(make_update(OWNER, "x"), context)  # not a time
    tasks.create(OWNER, "без срока", None, False, None, "command")

    async def listing(text):
        update = make_update(OWNER, text)
        await task_handlers.tasks_command(update, context)
        return reply_of(update)[0]

    everything = await listing("/tasks")
    assert "сегодняшняя" in everything and "завтрашняя" in everything and "без срока" in everything
    assert "сегодняшняя" in await listing("/tasks today")
    assert "завтрашняя" not in await listing("/tasks today")
    assert "Открытых задач нет" in await listing("/tasks overdue")
    clock.set(local(2026, 9, 26, 21, 0))
    assert "сегодняшняя" in await listing("/tasks overdue")

    other = make_update(SECOND_ADMIN, "/tasks")
    await task_handlers.tasks_command(other, context)
    assert "Открытых задач нет" in reply_of(other)[0]  # per-owner lists


@pytest.mark.asyncio
async def test_long_lists_are_truncated_with_a_hint(env) -> None:
    context, tasks, _, _ = env
    for index in range(task_handlers.MAX_LIST_LINES + 3):
        tasks.create(OWNER, f"задача {index}", None, False, None, "command")
    update = make_update(OWNER, "/tasks")
    await task_handlers.tasks_command(update, context)
    text = reply_of(update)[0]
    assert "…и ещё 3" in text and text.count("\n") == task_handlers.MAX_LIST_LINES + 1


@pytest.mark.asyncio
async def test_cancel_command(env) -> None:
    context, _, capture, _ = env
    await task_handlers.task_command(make_update(OWNER, "/task add купить хлеб"), context)
    assert capture.has_pending(OWNER)
    update = make_update(OWNER, "/cancel")
    await task_handlers.cancel_command(update, context)
    assert not capture.has_pending(OWNER) and "Отменено" in reply_of(update)[0]
    again = make_update(OWNER, "/cancel")
    await task_handlers.cancel_command(again, context)
    assert "Нечего отменять" in reply_of(again)[0]


# -- buttons -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_buttons_done_snooze_drop_and_repeat_press(env) -> None:
    context, tasks, _, clock = env
    task_id = await add_task(context)

    press = make_callback(OWNER, f"task:snooze:{task_id}:60")
    await callback_router(press, context)
    assert tasks.get(OWNER, task_id).next_check_at == clock.now() + timedelta(hours=1)
    press.callback_query.edit_message_text.assert_awaited_once()

    press = make_callback(OWNER, f"task:done:{task_id}")
    await callback_router(press, context)
    assert tasks.get(OWNER, task_id).status == "done"

    again = make_callback(OWNER, f"task:done:{task_id}")
    await callback_router(again, context)
    assert (
        again.callback_query.answer.await_args.kwargs.get("show_alert") is True
    )  # "already changed"
    again.callback_query.edit_message_text.assert_not_awaited()

    other = await add_task(context, text="/task add завтра в 10 удалить")
    await callback_router(make_callback(OWNER, f"task:drop:{other}"), context)
    assert tasks.get(OWNER, other).status == "dropped"


@pytest.mark.asyncio
async def test_the_done_confirmation_offers_an_undo_button_that_reopens_the_task(env) -> None:
    context, tasks, _, _ = env
    task_id = await add_task(context)

    done = make_callback(OWNER, f"task:done:{task_id}")
    await callback_router(done, context)
    (undo_data,) = callback_data(
        done.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    )
    assert undo_data == f"task:undo:{task_id}"

    undo = make_callback(OWNER, undo_data)
    await callback_router(undo, context)
    assert tasks.get(OWNER, task_id).status == "open"
    assert undo.callback_query.edit_message_text.await_args.kwargs.get("reply_markup") is None

    again = make_callback(OWNER, undo_data)
    await callback_router(again, context)
    assert again.callback_query.answer.await_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_the_drop_confirmation_also_offers_undo(env) -> None:
    context, tasks, _, _ = env
    task_id = await add_task(context)
    drop = make_callback(OWNER, f"task:drop:{task_id}")
    await callback_router(drop, context)
    (undo_data,) = callback_data(
        drop.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    )
    await callback_router(make_callback(OWNER, undo_data), context)
    assert tasks.get(OWNER, task_id).status == "open"


@pytest.mark.asyncio
async def test_another_admin_cannot_undo_someone_elses_task(env) -> None:
    context, tasks, _, _ = env
    task_id = await add_task(context)
    await callback_router(make_callback(OWNER, f"task:done:{task_id}"), context)
    press = make_callback(SECOND_ADMIN, f"task:undo:{task_id}")
    await callback_router(press, context)
    assert press.callback_query.answer.await_args.kwargs.get("show_alert") is True
    assert tasks.get(OWNER, task_id).status == "done"


@pytest.mark.asyncio
async def test_task_reopen_command_undoes_done_or_drop(env) -> None:
    context, tasks, _, _ = env
    task_id = await add_task(context)
    tasks.complete(OWNER, task_id)

    update = make_update(OWNER, f"/task reopen {task_id}")
    await task_handlers.task_command(update, context)
    assert "Возвращено в работу" in reply_of(update)[0]
    assert tasks.get(OWNER, task_id).status == "open"

    again = make_update(OWNER, f"/task reopen {task_id}")
    await task_handlers.task_command(again, context)
    assert reply_of(again)[0] == "Уже изменено."

    missing = make_update(OWNER, "/task reopen 999999")
    await task_handlers.task_command(missing, context)
    assert "не найдена" in reply_of(missing)[0]


@pytest.mark.asyncio
async def test_task_history_shows_done_and_missed_occurrences(env) -> None:
    context, tasks, _, clock = env
    task = tasks.create(OWNER, "зарядка", local(2026, 9, 25, 9, 0), False, "daily", "command")
    tasks.complete(OWNER, task.id)  # closes the 2026-09-25 09:00 occurrence as "done"

    update = make_update(OWNER, f"/task history {task.id}")
    await task_handlers.task_command(update, context)
    text = reply_of(update)[0]
    assert "выполнено 1, пропущено 0" in text
    assert "✅" in text


@pytest.mark.asyncio
async def test_task_history_is_empty_for_a_one_off_task(env) -> None:
    context, tasks, _, _ = env
    task_id = await add_task(context)
    update = make_update(OWNER, f"/task history {task_id}")
    await task_handlers.task_command(update, context)
    assert "пока нет истории" in reply_of(update)[0]


@pytest.mark.asyncio
async def test_task_history_respects_owner_isolation(env) -> None:
    context, tasks, _, _ = env
    task = tasks.create(OWNER, "зарядка", local(2026, 9, 25, 9, 0), False, "daily", "command")
    tasks.complete(OWNER, task.id)

    update = make_update(SECOND_ADMIN, f"/task history {task.id}")
    await task_handlers.task_command(update, context)
    assert "не найдена" in reply_of(update)[0]


@pytest.mark.asyncio
async def test_a_callback_from_another_admin_cannot_change_someone_elses_task(env) -> None:
    context, tasks, capture, _ = env
    task_id = await add_task(context)
    for data in (f"task:done:{task_id}", f"task:drop:{task_id}", f"task:snooze:{task_id}:30"):
        press = make_callback(SECOND_ADMIN, data)
        await callback_router(press, context)
        assert press.callback_query.answer.await_args.kwargs.get("show_alert") is True
        press.callback_query.edit_message_text.assert_not_awaited()
    assert tasks.get(OWNER, task_id).status == "open"
    assert tasks.get(OWNER, task_id).next_check_at == local(2026, 9, 27, 18, 0)

    # The same for someone else's draft: it does not exist for this caller.
    draft = capture.start(OWNER, "позвонить завтра в 10", "command").draft
    for action in ("ok", "edit", "no", "nodue"):
        press = make_callback(SECOND_ADMIN, f"task:{action}:{draft.draft_id}")
        await callback_router(press, context)
    assert capture.store.get_draft(OWNER, draft.draft_id) is not None
    assert tasks.list_tasks(SECOND_ADMIN) == []


@pytest.mark.asyncio
async def test_a_callback_from_a_non_admin_is_refused(env) -> None:
    context, tasks, _, _ = env
    task_id = await add_task(context)
    press = make_callback(STRANGER, f"task:done:{task_id}")
    await callback_router(press, context)
    assert press.callback_query.answer.await_args.kwargs.get("show_alert") is True
    assert tasks.get(OWNER, task_id).status == "open"


@pytest.mark.asyncio
async def test_malformed_or_unknown_callbacks_do_nothing_harmful(env) -> None:
    context, tasks, _, _ = env
    task_id = await add_task(context)
    for data in (
        "task:",
        "task:done",
        "task:done:abc",
        "task:launch:1",
        "task:snooze:1:zzz",
        "task:ok:ffffffff",
    ):
        press = make_callback(OWNER, data)
        await callback_router(press, context)
        press.callback_query.answer.assert_awaited()
    assert tasks.get(OWNER, task_id).status == "open"


@pytest.mark.asyncio
async def test_cancel_and_expired_draft_buttons(env) -> None:
    context, _, capture, clock = env
    draft = capture.start(OWNER, "позвонить завтра в 10", "command").draft
    press = make_callback(OWNER, f"task:no:{draft.draft_id}")
    await callback_router(press, context)
    assert "Отменено" in press.callback_query.edit_message_text.await_args.args[0]

    draft = capture.start(OWNER, "позвонить завтра в 10", "command").draft
    clock.set(clock.now() + timedelta(minutes=11))
    press = make_callback(OWNER, f"task:ok:{draft.draft_id}")
    await callback_router(press, context)
    assert press.callback_query.answer.await_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_mood_callbacks_still_route(env) -> None:
    context, _, _, _ = env
    with patch("app.handlers.callbacks.mood_callback", new=AsyncMock()) as mood:
        update = make_callback(OWNER, "mood:3")
        await callback_router(update, context)
    mood.assert_awaited_once()


# -- routing in messages.py ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pending_answer_never_reaches_the_contact_pipeline(env) -> None:
    context, _, capture, _ = env
    await task_handlers.task_command(make_update(OWNER, "/task add купить хлеб"), context)
    update = make_update(OWNER, "завтра в 9")
    with patch.object(messages_handler, "handle_incoming_text", new=AsyncMock()) as pipeline:
        await messages_handler.private_text_message(update, context)
    pipeline.assert_not_awaited()
    assert "купить хлеб" in reply_of(update)[0]


@pytest.mark.asyncio
async def test_text_without_a_pending_question_routes_exactly_as_before(env) -> None:
    context, _, _, _ = env
    update = make_update(OWNER, "просто привет")
    with patch.object(messages_handler, "handle_incoming_text", new=AsyncMock()) as pipeline:
        await messages_handler.private_text_message(update, context)
    pipeline.assert_awaited_once()
    update.effective_message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_non_admin_text_is_never_taken_as_an_answer(env) -> None:
    context, _, capture, _ = env
    await task_handlers.task_command(make_update(OWNER, "/task add купить хлеб"), context)
    update = make_update(STRANGER, "завтра в 9")
    with patch.object(messages_handler, "handle_incoming_text", new=AsyncMock()) as pipeline:
        await messages_handler.private_text_message(update, context)
    pipeline.assert_awaited_once()
    assert capture.has_pending(OWNER)  # the owner's question is untouched


# -- locales -------------------------------------------------------------------------------


def test_task_strings_exist_in_both_locales_with_matching_placeholders() -> None:
    ru = json.loads((LOCALES / "ru.json").read_text(encoding="utf-8"))
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    keys = {key for key in ru if key.startswith("task_")}
    assert keys and keys == {key for key in en if key.startswith("task_")}
    for key in keys:
        assert re.findall(r"\{(\w+)\}", ru[key]) == re.findall(r"\{(\w+)\}", en[key]), key
    assert "/task" in ru["help_message"] and "/task" in en["help_message"]


# -- trigger phrases (WI-3.3) --------------------------------------------------------------


async def route(context, update):
    with patch.object(messages_handler, "handle_incoming_text", new=AsyncMock()) as pipeline:
        await messages_handler.private_text_message(update, context)
    return pipeline


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "напомни завтра в 18:00 позвонить маме",
        "Напомнить завтра в 18:00 позвонить маме",
        "remind me tomorrow at 6pm to call mom",
        "задача: завтра в 18:00 позвонить маме",
        "task: tomorrow 18:00 call mom",
    ],
)
async def test_trigger_phrases_start_capture_and_never_reach_the_contact_pipeline(
    env, text
) -> None:
    context, tasks, _, _ = env
    update = make_update(OWNER, text)
    pipeline = await route(context, update)
    pipeline.assert_not_awaited()
    reply, markup = reply_of(update)
    assert "воскресенье, 27 сентября, 18:00" in reply
    assert [d.split(":")[1] for d in callback_data(markup)] == ["ok", "edit", "no"]
    assert tasks.list_tasks(OWNER) == []  # never writes without confirmation


@pytest.mark.asyncio
async def test_a_confirmed_trigger_task_has_source_chat(env) -> None:
    context, tasks, _, _ = env
    update = make_update(OWNER, "напомни завтра в 18:00 позвонить маме")
    await messages_handler.private_text_message(update, context)
    ok = next(d for d in callback_data(reply_of(update)[1]) if d.startswith("task:ok:"))
    await callback_router(make_callback(OWNER, ok), context)
    (task,) = tasks.list_tasks(OWNER)
    assert (task.title, task.source) == ("позвонить маме", "chat")


@pytest.mark.asyncio
async def test_a_trigger_without_a_time_asks_when(env) -> None:
    context, _, capture, _ = env
    update = make_update(OWNER, "напомни купить хлеб")
    await route(context, update)
    assert "Когда напомнить" in reply_of(update)[0] and capture.has_pending(OWNER)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text", ["просто привет", "напоминание о встрече", "задача выполнена", "remind"]
)
async def test_text_that_only_resembles_a_trigger_routes_as_before(env, text) -> None:
    context, _, _, _ = env
    update = make_update(OWNER, text)
    pipeline = await route(context, update)
    pipeline.assert_awaited_once()
    update.effective_message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_setting_turns_triggers_off(env) -> None:
    context, _, capture, _ = env
    capture.settings.set("assistant_task_triggers_enabled", OWNER, "0")
    update = make_update(OWNER, "напомни завтра в 18:00 позвонить маме")
    pipeline = await route(context, update)
    pipeline.assert_awaited_once()  # back to today's routing
    # The setting is per owner: the second admin still gets capture.
    other = make_update(SECOND_ADMIN, "напомни завтра в 18:00 позвонить маме")
    assert (await route(context, other)).await_count == 0


@pytest.mark.asyncio
async def test_a_non_admin_trigger_text_is_ordinary_contact_text(env) -> None:
    context, _, capture, _ = env
    update = make_update(STRANGER, "напомни завтра в 18:00 позвонить маме")
    pipeline = await route(context, update)
    pipeline.assert_awaited_once()
    assert not capture.has_pending(STRANGER)


@pytest.mark.asyncio
async def test_triggers_win_over_an_active_assistant_profile_and_ignore_ai_replies(env) -> None:
    from app.services.assistant_service import AssistantService

    context, _, _, _ = env
    assistant = MagicMock(spec=AssistantService)
    assistant.is_active.return_value = True
    assistant.reply = AsyncMock(return_value="ответ ассистента")
    context.bot_data["assistant_service"] = assistant  # active profile, as in production

    update = make_update(OWNER, "напомни завтра в 18:00 позвонить маме")
    pipeline = await route(context, update)
    assistant.reply.assert_not_awaited()
    pipeline.assert_not_awaited()
    assert "Создать задачу" in reply_of(update)[0]

    # Anything else still goes to the assistant, exactly as before.
    plain = make_update(OWNER, "расскажи анекдот")
    await route(context, plain)
    assistant.reply.assert_awaited_once()


@pytest.mark.asyncio
async def test_business_trigger_text_is_ignored(env) -> None:
    context, _, capture, _ = env
    update = make_update(OWNER, "напомни завтра в 18:00 позвонить маме")
    update.effective_message.business_connection_id = "connection"
    pipeline = await route(context, update)
    pipeline.assert_not_awaited()
    update.effective_message.reply_text.assert_not_awaited()
    assert not capture.has_pending(OWNER)


# -- recurring tasks in the chat ---------------------------------------------------------


@pytest.mark.asyncio
async def test_the_draft_and_the_created_message_show_the_repeat_rule(env) -> None:
    context, tasks, _, _ = env
    update = make_update(OWNER, "/task add каждую пятницу в 18:00 отчёт")
    await task_handlers.task_command(update, context)
    text, markup = reply_of(update)
    assert "пятница, 2 октября, 18:00" in text and "🔁 Повторяется: каждую пятницу" in text

    ok = next(d for d in callback_data(markup) if d.startswith("task:ok:"))
    press = make_callback(OWNER, ok)
    await callback_router(press, context)
    assert (
        "🔁 Повторяется: каждую пятницу"
        in press.callback_query.edit_message_text.await_args.args[0]
    )
    (task,) = tasks.list_tasks(OWNER)
    assert task.recurrence == "weekly:FRI"


@pytest.mark.asyncio
async def test_a_one_off_draft_has_no_repeat_line(env) -> None:
    context, _, _, _ = env
    update = make_update(OWNER, "/task add завтра в 18:00 отчёт")
    await task_handlers.task_command(update, context)
    assert "Повторяется" not in reply_of(update)[0]


@pytest.mark.asyncio
async def test_a_trigger_phrase_can_start_a_series(env) -> None:
    context, _, _, _ = env
    update = make_update(OWNER, "напомни каждый день в 9 пить воду")
    with patch.object(messages_handler, "handle_incoming_text", new=AsyncMock()) as pipeline:
        await messages_handler.private_text_message(update, context)
    pipeline.assert_not_awaited()
    assert "🔁 Повторяется: каждый день" in reply_of(update)[0]
