"""Owner task commands, confirmation buttons and pending-question replies (WI-3.2).

Owner-only, private chat only; Telegram Business updates are ignored. Handlers stay thin: the
dialog lives in ``AssistantTaskCapture`` and the lifecycle in ``AssistantTaskService``.
Callback data (all under 64 bytes): ``task:ok|edit|no|nodue:<draft_id>`` for drafts and
``task:done|drop:<id>``, ``task:snooze:<id>:<minutes>`` for tasks. Every callback checks that
the caller is an admin **and** owns the task; ``require_admin`` is not used there because it
replies through ``effective_message``.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.auth.admin import is_admin, require_admin
from app.handlers.helpers import get_language, is_business_update
from app.i18n import translate
from app.models.assistant_task import AssistantTask
from app.services.assistant_pause_service import AssistantPauseService
from app.services.assistant_service import AssistantService
from app.services.assistant_task_capture import (
    ASK_TITLE_TOO_LONG,
    AssistantTaskCapture,
    CaptureView,
)
from app.services.assistant_task_extractor import AssistantTaskExtractor
from app.services.assistant_task_service import AssistantTaskService, TaskError
from app.services.assistant_time_grammar import (
    ASK_INVALID,
    ASK_NIGHT,
    ASK_PAST,
    ASK_VAGUE,
    strip_trigger,
    task_list_mode,
)

logger = logging.getLogger(__name__)

DEFAULT_SNOOZE_MINUTES = 60
MAX_LIST_LINES = 30
_SNOOZE_ARG = re.compile(r"^(\d+)\s*([mhd]?)$", re.IGNORECASE)
_UNIT_MINUTES = {"": 1, "m": 1, "h": 60, "d": 1440}

_ASK_WHEN_KEYS = {
    ASK_INVALID: "task_ask_when_invalid",
    ASK_VAGUE: "task_ask_when_vague",
    ASK_NIGHT: "task_ask_when_night",
    ASK_PAST: "task_ask_when_past",
}


def _services(
    context: ContextTypes.DEFAULT_TYPE,
) -> tuple[AssistantTaskService, AssistantTaskCapture] | None:
    tasks = context.bot_data.get("assistant_task_service")
    capture = context.bot_data.get("assistant_task_capture")
    if isinstance(tasks, AssistantTaskService) and isinstance(capture, AssistantTaskCapture):
        return tasks, capture
    return None


def _button(lang: str, key: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(translate(key, lang), callback_data=data)


def _task_buttons(lang: str, task: AssistantTask) -> InlineKeyboardMarkup:
    snooze = f"task:snooze:{task.id}:{DEFAULT_SNOOZE_MINUTES}"
    return InlineKeyboardMarkup(
        [
            [
                _button(lang, "task_btn_done", f"task:done:{task.id}"),
                _button(lang, "task_btn_snooze", snooze),
                _button(lang, "task_btn_drop", f"task:drop:{task.id}"),
            ]
        ]
    )


def _undo_button(lang: str, task_id: int) -> InlineKeyboardMarkup:
    """One tap to reverse a stray "done"/"drop" tap, right on the confirmation message."""

    return InlineKeyboardMarkup([[_button(lang, "task_btn_undo", f"task:undo:{task_id}")]])


def render_view(
    capture: AssistantTaskCapture, view: CaptureView, owner_id: int, lang: str
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Text and buttons for the next step of the capture dialog."""

    draft = view.draft
    if view.kind == "expired" or draft is None:
        return translate("task_draft_expired", lang), None
    cancel = _button(lang, "task_btn_cancel", f"task:no:{draft.draft_id}")

    if view.kind == "confirm":
        if draft.due is None:
            text = translate("task_draft_untimed", lang, title=draft.title)
        else:
            when = capture.format_due(owner_id, draft.due, lang)
            key = "task_draft_rolled" if view.rolled_to_tomorrow else "task_draft"
            text = translate(key, lang, title=draft.title, when=when)
            if draft.recurrence:
                rule = capture.format_recurrence(draft.recurrence, lang)
                text += translate("task_draft_repeat", lang, rule=rule)
        keyboard = [
            [
                _button(lang, "task_btn_create", f"task:ok:{draft.draft_id}"),
                _button(lang, "task_btn_edit", f"task:edit:{draft.draft_id}"),
                cancel,
            ]
        ]
        return text, InlineKeyboardMarkup(keyboard)

    if view.kind == "ask_title":
        key = "task_ask_title_long" if view.reason == ASK_TITLE_TOO_LONG else "task_ask_title"
        return translate(key, lang), InlineKeyboardMarkup([[cancel]])

    if view.reason is None:  # "Изменить": the owner is asked to write the task again
        return translate("task_ask_edit", lang), InlineKeyboardMarkup([[cancel]])
    key = _ASK_WHEN_KEYS.get(view.reason)
    if key:
        text = translate(key, lang)
    else:
        text = translate("task_ask_when", lang, title=draft.title or "…")
    no_due = _button(lang, "task_btn_no_due", f"task:nodue:{draft.draft_id}")
    return text, InlineKeyboardMarkup([[no_due, cancel]])


def _parse_snooze_minutes(text: str) -> int | None:
    if not text:
        return DEFAULT_SNOOZE_MINUTES
    match = _SNOOZE_ARG.match(text.strip())
    if match is None:
        return None
    minutes = int(match.group(1)) * _UNIT_MINUTES[match.group(2).lower()]
    return minutes if 1 <= minutes <= 60 * 24 * 30 else None


def _split_id(text: str) -> tuple[int | None, str]:
    parts = text.split(maxsplit=1)
    if not parts or not parts[0].lstrip("#").isdigit():
        return None, text
    return int(parts[0].lstrip("#")), parts[1].strip() if len(parts) > 1 else ""


# -- commands ---------------------------------------------------------------------------


async def task_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/task add|done|drop|snooze|edit``."""

    message = update.effective_message
    if message is None or update.effective_user is None or is_business_update(update):
        return
    if not await require_admin(update, context):
        return
    lang = get_language(update, context)
    services = _services(context)
    if services is None:
        await message.reply_text(translate("task_not_configured", lang))
        return
    tasks, capture = services
    owner_id = update.effective_user.id
    _note_interaction(context, owner_id)

    body = (message.text or "").partition(" ")[2].strip()
    sub, _, arg = body.partition(" ")
    sub, arg = sub.lower(), arg.strip()

    if not sub:
        await message.reply_text(translate("task_help", lang))
        return

    if sub == "add":
        if not arg:
            await message.reply_text(translate("task_help", lang))
            return
        view = capture.start(owner_id, arg, "command")
        text, markup = render_view(capture, view, owner_id, lang)
        await message.reply_text(text, reply_markup=markup)
        return

    task_id, rest = _split_id(arg)
    if sub not in ("done", "drop", "snooze", "edit", "reopen", "history") or task_id is None:
        await message.reply_text(translate("task_usage", lang))
        return
    task = tasks.get(owner_id, task_id)
    if task is None:
        await message.reply_text(translate("task_not_found", lang, id=task_id))
        return

    if sub == "history":
        await message.reply_text(_task_history_text(tasks, capture, owner_id, task, lang))
    elif sub == "done":
        changed = tasks.complete(owner_id, task_id)
        key = "task_done_ok" if changed else "task_already_changed"
        await message.reply_text(translate(key, lang, id=task_id, title=task.title))
    elif sub == "reopen":
        changed = tasks.reopen(owner_id, task_id)
        key = "task_reopened" if changed else "task_already_changed"
        await message.reply_text(translate(key, lang, id=task_id, title=task.title))
    elif sub == "drop":
        changed = tasks.drop(owner_id, task_id)
        key = "task_dropped" if changed else "task_already_changed"
        await message.reply_text(translate(key, lang, id=task_id, title=task.title))
    elif sub == "snooze":
        minutes = _parse_snooze_minutes(rest)
        if minutes is None:
            await message.reply_text(translate("task_usage", lang))
            return
        await message.reply_text(_snooze(tasks, capture, owner_id, task, minutes, lang)[0])
    else:
        parsed = capture.parse_when(owner_id, rest)
        if parsed.due is None:
            await message.reply_text(translate("task_edit_needs_time", lang, id=task_id))
            return
        if not tasks.update(owner_id, task_id, due_utc=parsed.due):
            await message.reply_text(translate("task_already_changed", lang))
            return
        when = capture.format_due(owner_id, parsed.due, lang)
        text = translate("task_edit_ok", lang, id=task_id, title=task.title, when=when)
        await message.reply_text(text)


def _snooze(
    tasks: AssistantTaskService,
    capture: AssistantTaskCapture,
    owner_id: int,
    task: AssistantTask,
    minutes: int,
    lang: str,
) -> tuple[str, bool]:
    """Snooze and return (reply text, whether a row changed)."""

    try:
        changed = tasks.snooze(owner_id, task.id, minutes)
    except TaskError:
        return translate("task_usage", lang), False
    if not changed:
        return translate("task_already_changed", lang), False
    until = tasks.clock.now() + timedelta(minutes=minutes)
    when = capture.format_due(owner_id, until, lang)
    return translate("task_snoozed", lang, id=task.id, title=task.title, when=when), True


async def tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/tasks [today|overdue|all]``."""

    message = update.effective_message
    if message is None or update.effective_user is None or is_business_update(update):
        return
    if not await require_admin(update, context):
        return
    lang = get_language(update, context)
    services = _services(context)
    if services is None:
        await message.reply_text(translate("task_not_configured", lang))
        return
    tasks, capture = services
    owner_id = update.effective_user.id

    mode = (message.text or "").partition(" ")[2].strip().lower()
    _note_interaction(context, owner_id)
    await message.reply_text(_task_list_text(tasks, capture, owner_id, mode, lang))


def _task_list_text(
    tasks: AssistantTaskService,
    capture: AssistantTaskCapture,
    owner_id: int,
    mode: str,
    lang: str,
) -> str:
    """The text of ``/tasks [today|overdue|all]``, also used for "какие у меня задачи?"."""

    listed = tasks.list_tasks(owner_id, include_closed=(mode == "all"))
    now = tasks.clock.now()
    zone = tasks.owner_zone(owner_id)
    if mode == "today":
        today = now.astimezone(zone).date()
        listed = [t for t in listed if t.due_at and t.due_at.astimezone(zone).date() == today]
    elif mode == "overdue":
        listed = [t for t in listed if t.due_at and t.due_at < now]

    if not listed:
        return translate("task_list_empty", lang)
    lines = [translate("task_list_header", lang, count=len(listed))]
    for task in listed[:MAX_LIST_LINES]:
        marker = {"done": "✅ ", "dropped": "🗑 "}.get(task.status, "")
        if task.due_at is None:
            line = translate("task_list_line_untimed", lang, id=task.id, title=task.title)
        else:
            when = capture.format_due(owner_id, task.due_at, lang)
            line = translate("task_list_line", lang, id=task.id, when=when, title=task.title)
        lines.append(marker + line)
    if len(listed) > MAX_LIST_LINES:
        lines.append(translate("task_list_more", lang, count=len(listed) - MAX_LIST_LINES))
    return "\n".join(lines)


def _task_history_text(
    tasks: AssistantTaskService,
    capture: AssistantTaskCapture,
    owner_id: int,
    task: AssistantTask,
    lang: str,
) -> str:
    """The text of ``/task history <id>`` (WI-3.12): done/missed counts and recent occurrences."""

    stats, recent = tasks.run_history(owner_id, task.id)
    if not recent:
        return translate("task_history_empty", lang, id=task.id, title=task.title)
    lines = [
        translate(
            "task_history_header",
            lang,
            title=task.title,
            done=stats["done"],
            missed=stats["missed"],
        )
    ]
    for run in recent:
        when = capture.format_due(owner_id, run.due_at, lang)
        key = "task_history_line_done" if run.status == "done" else "task_history_line_missed"
        lines.append(translate(key, lang, when=when))
    return "\n".join(lines)


def _note_interaction(context: ContextTypes.DEFAULT_TYPE, owner_id: int) -> None:
    """Any task command or button counts as the owner answering: streak 0, auto-pause off."""

    pause = context.bot_data.get("assistant_pause_service")
    if isinstance(pause, AssistantPauseService):
        pause.reset(owner_id)


async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/pause <N>m|<N>h|<N>d|until HH:MM`` (at most 30 days); no argument = status."""

    message = update.effective_message
    if message is None or update.effective_user is None or is_business_update(update):
        return
    if not await require_admin(update, context):
        return
    lang = get_language(update, context)
    pause = context.bot_data.get("assistant_pause_service")
    services = _services(context)
    if not isinstance(pause, AssistantPauseService) or services is None:
        await message.reply_text(translate("task_not_configured", lang))
        return
    capture = services[1]
    owner_id = update.effective_user.id
    argument = (message.text or "").partition(" ")[2].strip()

    if not argument:
        until = pause.paused_until(owner_id)
        if until is not None:
            when = capture.format_due(owner_id, until, lang)
            await message.reply_text(translate("task_pause_status", lang, when=when))
        elif pause.auto_paused(owner_id):
            await message.reply_text(translate("task_pause_status_auto", lang))
        else:
            await message.reply_text(translate("task_pause_help", lang))
        return
    until = pause.pause(owner_id, argument)
    if until is None:
        await message.reply_text(translate("task_pause_help", lang))
        return
    when = capture.format_due(owner_id, until, lang)
    await message.reply_text(translate("task_paused", lang, when=when))


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/resume``: lift both pauses and answer with the due and overdue tasks."""

    message = update.effective_message
    if message is None or update.effective_user is None or is_business_update(update):
        return
    if not await require_admin(update, context):
        return
    lang = get_language(update, context)
    pause = context.bot_data.get("assistant_pause_service")
    services = _services(context)
    if not isinstance(pause, AssistantPauseService) or services is None:
        await message.reply_text(translate("task_not_configured", lang))
        return
    tasks, capture = services
    owner_id = update.effective_user.id
    pause.resume(owner_id)
    overdue = _task_list_text(tasks, capture, owner_id, "overdue", lang)
    if overdue == translate("task_list_empty", lang):
        overdue = translate("task_resume_nothing_due", lang)
    await message.reply_text(translate("task_resumed", lang) + "\n\n" + overdue)


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/cancel``: drop the pending question and its draft."""

    message = update.effective_message
    if message is None or update.effective_user is None or is_business_update(update):
        return
    if not await require_admin(update, context):
        return
    lang = get_language(update, context)
    services = _services(context)
    cancelled = services is not None and services[1].cancel(update.effective_user.id)
    key = "task_cancelled" if cancelled else "task_nothing_to_cancel"
    await message.reply_text(translate(key, lang))


# -- pending question -------------------------------------------------------------------


async def consume_pending_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Use the owner's text as the answer to a pending question. True when it was consumed.

    Called from ``messages.py`` after the admin check and before assistant and contact
    routing, so an answer never reaches the contact pipeline.
    """

    message = update.effective_message
    user = update.effective_user
    admin_ids = context.bot_data.get("admin_user_ids", set())
    if message is None or user is None or not message.text:
        return False
    if not isinstance(admin_ids, set) or not is_admin(user.id, admin_ids):
        return False
    services = _services(context)
    if services is None or not services[1].has_pending(user.id):
        return False
    capture = services[1]
    lang = get_language(update, context)
    view = capture.reply(user.id, message.text)
    if view.kind == "nothing_pending":
        return False
    text, markup = render_view(capture, view, user.id, lang)
    await message.reply_text(text, reply_markup=markup)
    return True


async def handle_trigger_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Start task capture when an owner's text begins with a trigger phrase (WI-3.3).

    Triggers: ``напомни``, ``напомнить``, ``remind me``, ``задача:``, ``task:``. Runs before
    assistant and contact routing, with or without an active assistant profile, and is gated by
    ``assistant_task_triggers_enabled`` (not by ``ai_replies_enabled``). No LLM is involved and
    nothing is stored before the owner confirms. Returns True when the text was consumed.
    """

    message = update.effective_message
    user = update.effective_user
    admin_ids = context.bot_data.get("admin_user_ids", set())
    if message is None or user is None or not message.text or is_business_update(update):
        return False
    if not isinstance(admin_ids, set) or not is_admin(user.id, admin_ids):
        return False
    is_trigger = strip_trigger(message.text)[0]
    list_mode = None if is_trigger else task_list_mode(message.text)
    if not is_trigger and list_mode is None:
        return False
    services = _services(context)
    if services is None:
        return False
    capture = services[1]
    if not capture.settings.get_bool("assistant_task_triggers_enabled", user.id):
        return False
    _note_interaction(context, user.id)
    if list_mode is not None:  # "какие у меня задачи?": answer from the database, no model
        lang = get_language(update, context)
        await message.reply_text(_task_list_text(services[0], capture, user.id, list_mode, lang))
        return True
    lang = get_language(update, context)
    view = capture.start(user.id, message.text, "chat")
    text, markup = render_view(capture, view, user.id, lang)
    await message.reply_text(text, reply_markup=markup)
    return True


async def note_owner_activity(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Clear the "bot is blocked" flag on any update from an owner (message, command, callback).

    A blocked owner cannot receive messages, so an update from them proves the block is gone.
    Registered in group -1: it runs before the other handlers and never stops them.
    """

    user = update.effective_user
    admin_ids = context.bot_data.get("admin_user_ids", set())
    if user is None or not isinstance(admin_ids, set) or not is_admin(user.id, admin_ids):
        return
    services = _services(context)
    if services is None:
        return
    settings = services[1].settings
    if settings.get_bool("assistant_blocked", user.id):
        settings.set("assistant_blocked", user.id, "0")


async def handle_free_form_task(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Offer a task draft for a free-form message in an active assistant chat (WI-3.3b).

    The model only decides *whether* the message is a task and copies the title and the time
    words; the time itself is resolved by the grammar and the owner always confirms. Ordinary
    chat (no time expression, no intent cue) never reaches the model. Returns True when the
    message was turned into a draft; otherwise routing continues as before.
    """

    message = update.effective_message
    user = update.effective_user
    admin_ids = context.bot_data.get("admin_user_ids", set())
    if message is None or user is None or not message.text or is_business_update(update):
        return False
    if not isinstance(admin_ids, set) or not is_admin(user.id, admin_ids):
        return False
    assistant = context.bot_data.get("assistant_service")
    extractor = context.bot_data.get("assistant_task_extractor")
    services = _services(context)
    if not isinstance(assistant, AssistantService) or services is None:
        return False
    if not isinstance(extractor, AssistantTaskExtractor) or not assistant.is_active(user.id):
        return False
    tasks, capture = services
    if not capture.settings.get_bool("assistant_task_extraction_enabled", user.id):
        return False
    text = message.text
    if strip_trigger(text)[0] or task_list_mode(text) is not None:
        return False  # handled by the deterministic paths

    default_time = capture.settings.get_time("assistant_default_time", user.id)
    candidate = extractor.classify(text, tasks.clock.now(), tasks.owner_zone(user.id), default_time)
    if not candidate.is_candidate:
        return False
    lang = get_language(update, context)
    try:
        extraction = await extractor.extract(user.id, text)
    except Exception:
        logger.exception("Task extraction failed; continuing with the normal assistant reply")
        return False
    if extraction is None:
        if candidate.strong:  # a time was clearly there, so say what to do instead of guessing
            await message.reply_text(translate("task_extract_unclear", lang))
        return False
    if not extraction.is_task or not extraction.title:
        return False

    phrase = f"{extraction.when} {extraction.title}" if extraction.when else extraction.title
    _note_interaction(context, user.id)
    view = capture.start(user.id, phrase, "chat")
    reply_text, markup = render_view(capture, view, user.id, lang)
    await message.reply_text(reply_text, reply_markup=markup)
    return True


# -- buttons ----------------------------------------------------------------------------


async def task_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route ``task:*`` callback queries."""

    query = update.callback_query
    if query is None or query.from_user is None:
        return
    lang = get_language(update, context)
    admin_ids = context.bot_data.get("admin_user_ids", set())
    owner_id = query.from_user.id
    if not isinstance(admin_ids, set) or not is_admin(owner_id, admin_ids):
        await query.answer(translate("task_not_owner", lang), show_alert=True)
        return
    services = _services(context)
    if services is None:
        await query.answer(translate("task_not_configured", lang), show_alert=True)
        return
    tasks, capture = services
    _note_interaction(context, owner_id)

    parts = (query.data or "").split(":")
    action, args = (parts[1] if len(parts) > 1 else ""), parts[2:]

    if action in ("ok", "edit", "no", "nodue") and args:
        await _draft_callback(query, capture, owner_id, action, args[0], lang)
        return
    if action in ("done", "drop", "snooze", "tomorrow", "undo") and args and args[0].isdigit():
        task_id = int(args[0])
        await _task_callback(query, tasks, capture, owner_id, action, task_id, args[1:], lang)
        return
    await query.answer(translate("task_usage", lang))


async def _draft_callback(
    query, capture: AssistantTaskCapture, owner_id: int, action: str, draft_id: str, lang: str
) -> None:
    if action == "ok":
        task = capture.confirm(owner_id, draft_id)
        if task is None:
            await query.answer(translate("task_draft_expired", lang), show_alert=True)
            return
        if task.due_at is None:
            text = translate("task_created_untimed", lang, id=task.id, title=task.title)
        else:
            when = capture.format_due(owner_id, task.due_at, lang)
            text = translate("task_created", lang, id=task.id, title=task.title, when=when)
            if task.recurrence:
                rule = capture.format_recurrence(task.recurrence, lang)
                text += translate("task_draft_repeat", lang, rule=rule)
        await query.answer()
        await query.edit_message_text(text, reply_markup=_task_buttons(lang, task))
        return
    if action == "no":
        cancelled = capture.cancel(owner_id, draft_id)
        key = "task_cancelled" if cancelled else "task_draft_expired"
        await query.answer()
        await query.edit_message_text(translate(key, lang))
        return
    if action == "edit":
        view = capture.edit(owner_id, draft_id)
    else:
        view = capture.no_due(owner_id, draft_id)
    text, markup = render_view(capture, view, owner_id, lang)
    await query.answer()
    await query.edit_message_text(text, reply_markup=markup)


async def _task_callback(
    query,
    tasks: AssistantTaskService,
    capture: AssistantTaskCapture,
    owner_id: int,
    action: str,
    task_id: int,
    extra: list[str],
    lang: str,
) -> None:
    task = tasks.get(owner_id, task_id)  # ownership: None for another admin's task
    if task is None:
        await query.answer(translate("task_not_found", lang, id=task_id), show_alert=True)
        return
    undo_markup = None
    if action == "done":
        changed = tasks.complete(owner_id, task_id)
        text = translate("task_done_ok", lang, id=task_id, title=task.title)
        undo_markup = _undo_button(lang, task_id)
    elif action == "drop":
        changed = tasks.drop(owner_id, task_id)
        text = translate("task_dropped", lang, id=task_id, title=task.title)
        undo_markup = _undo_button(lang, task_id)
    elif action == "undo":
        changed = tasks.reopen(owner_id, task_id)
        text = translate("task_reopened", lang, id=task_id, title=task.title)
    elif action == "tomorrow":
        changed = tasks.postpone_to_tomorrow(owner_id, task_id)
        text = translate("task_tomorrow_ok", lang, id=task_id, title=task.title)
    else:
        minutes = _parse_snooze_minutes(extra[0] if extra else "")
        if minutes is None:
            await query.answer(translate("task_usage", lang))
            return
        text, changed = _snooze(tasks, capture, owner_id, task, minutes, lang)
    if not changed:
        await query.answer(translate("task_already_changed", lang), show_alert=True)
        return
    await query.answer()
    await query.edit_message_text(text, reply_markup=undo_markup)
