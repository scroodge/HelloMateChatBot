"""Owner assistant memory: ``/memory``, "запомни ...", the "Запомнил" note and [Забыть] (WI-1.3).

Owner-only, private chat only; Telegram Business updates are ignored. Automatic capture runs
*after* the assistant's reply, in the background, so it never delays or breaks the chat; when it
stores something the owner sees a short note with a [Забыть] button (setting
``assistant_memory_notify``). Callback data: ``mem:forget:<id>``. Explicit "запомни ..." and
``/remember`` in an active assistant chat store a permanent, user-confirmed memory; anywhere else
``/remember`` keeps writing notes for the contact pipeline, unchanged.
"""

from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.auth.admin import is_admin, require_admin
from app.handlers.helpers import get_language, is_business_update
from app.i18n import translate
from app.models.assistant_memory import AssistantMemory
from app.services.assistant_memory_filter import AssistantMemoryCapture, extract_explicit
from app.services.assistant_memory_service import MAX_CONTENT_CHARS, RememberResult
from app.services.assistant_service import AssistantService

logger = logging.getLogger(__name__)

MAX_LIST_LINES = 30
_RESULT_KEYS = {
    "stored": "memory_saved",
    "duplicate": "memory_already",
    "promoted": "memory_promoted",
    "secret": "memory_secret",
    "too_long": "memory_too_long",
    "empty": "memory_usage",
}


def _capture(context: ContextTypes.DEFAULT_TYPE) -> AssistantMemoryCapture | None:
    service = context.bot_data.get("assistant_memory_capture")
    return service if isinstance(service, AssistantMemoryCapture) else None


def _assistant_active(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    admin_ids = context.bot_data.get("admin_user_ids", set())
    service = context.bot_data.get("assistant_service")
    return (
        isinstance(admin_ids, set)
        and is_admin(user_id, admin_ids)
        and isinstance(service, AssistantService)
        and service.is_active(user_id)
    )


def _forget_button(lang: str, memory_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    translate("memory_btn_forget", lang), callback_data=f"mem:forget:{memory_id}"
                )
            ]
        ]
    )


def _result_text(result: RememberResult, lang: str) -> str:
    key = _RESULT_KEYS[result.status]
    text = result.memory.content if result.memory is not None else ""
    return translate(key, lang, text=text, limit=MAX_CONTENT_CHARS)


async def _guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if update.effective_message is None or update.effective_user is None:
        return False
    if update.effective_chat is None or update.effective_chat.type != "private":
        return False
    if is_business_update(update):
        return False
    return await require_admin(update, context)


# -- explicit requests --------------------------------------------------------------------


async def _store_explicit(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    lang = get_language(update, context)
    capture = _capture(context)
    message = update.effective_message
    if capture is None:
        await message.reply_text(translate("task_not_configured", lang))
        return
    try:
        result = await capture.remember_explicit(update.effective_user.id, text)
    except Exception:
        logger.exception("Explicit assistant memory write failed")
        await message.reply_text(translate("memory_failed", lang))
        return
    markup = _forget_button(lang, result.memory.id) if result.memory is not None else None
    await message.reply_text(_result_text(result, lang), reply_markup=markup)


async def handle_explicit_remember(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """An explicit "запомни ..." in an active assistant chat. True when it was consumed."""

    message = update.effective_message
    if message is None or update.effective_user is None or not message.text:
        return False
    if not _assistant_active(context, update.effective_user.id):
        return False
    payload = extract_explicit(message.text)
    if payload is None:
        return False
    await _store_explicit(update, context, payload)
    return True


async def remember_for_assistant(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str
) -> bool:
    """``/remember <text>`` while an assistant profile is active. False = use the old behaviour."""

    if update.effective_user is None or not _assistant_active(context, update.effective_user.id):
        return False
    await _store_explicit(update, context, text)
    return True


# -- automatic capture --------------------------------------------------------------------


def schedule_auto_capture(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """Evaluate the owner's message for memory in the background, after the reply went out."""

    capture = _capture(context)
    chat = update.effective_chat
    user = update.effective_user
    if capture is None or chat is None or user is None or not capture.capture_enabled(user.id):
        return
    lang = get_language(update, context)
    context.application.create_task(
        _capture_and_notify(context, capture, user.id, chat.id, text, lang)
    )


async def _capture_and_notify(
    context: ContextTypes.DEFAULT_TYPE,
    capture: AssistantMemoryCapture,
    owner_id: int,
    chat_id: int,
    text: str,
    lang: str,
) -> None:
    result = await capture.auto_capture(owner_id, text)
    if result is None or result.memory is None or not capture.notify_enabled(owner_id):
        return
    try:
        await context.bot.send_message(
            chat_id,
            translate("memory_saved", lang, text=result.memory.content),
            reply_markup=_forget_button(lang, result.memory.id),
        )
    except Exception:
        logger.warning("Could not send the memory note", exc_info=True)


# -- /memory ------------------------------------------------------------------------------


def _line(memory: AssistantMemory) -> str:
    mark = "📌" if memory.permanence == "permanent" else "•"
    return f"#{memory.id} {mark} {memory.content}"


async def memory_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/memory`` lists; ``/memory forget <id>``; ``/memory on|off`` switches auto-capture."""

    if not await _guard(update, context):
        return
    lang = get_language(update, context)
    message = update.effective_message
    owner_id = update.effective_user.id
    capture = _capture(context)
    if capture is None:
        await message.reply_text(translate("task_not_configured", lang))
        return

    args = [arg.lower() for arg in context.args or []]
    if not args:
        enabled = capture.capture_enabled(owner_id)
        state = translate("memory_state_on" if enabled else "memory_state_off", lang)
        memories = capture.memory.list_memories(owner_id, limit=MAX_LIST_LINES)
        if not memories:
            await message.reply_text(translate("memory_list_empty", lang, state=state))
            return
        title = translate("memory_list_title", lang, count=len(memories), state=state)
        hint = translate("memory_list_hint", lang)
        await message.reply_text("\n".join([title, *(_line(m) for m in memories), "", hint]))
        return
    if args[0] in ("on", "off") and len(args) == 1:
        capture.set_capture(owner_id, args[0] == "on")
        await message.reply_text(translate(f"memory_capture_{args[0]}", lang))
        return
    if args[0] == "forget" and len(args) == 2 and args[1].isdigit():
        memory = capture.memory.get(owner_id, int(args[1]))
        if memory is None or not capture.memory.forget(owner_id, memory.id):
            await message.reply_text(translate("memory_forget_missing", lang))
            return
        await message.reply_text(translate("memory_forgotten", lang, text=memory.content))
        return
    await message.reply_text(translate("memory_usage", lang))


async def memory_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route ``mem:forget:<id>`` (the [Забыть] button under a "Запомнил" note)."""

    query = update.callback_query
    if query is None or query.from_user is None:
        return
    lang = get_language(update, context)
    admin_ids = context.bot_data.get("admin_user_ids", set())
    owner_id = query.from_user.id
    if not isinstance(admin_ids, set) or not is_admin(owner_id, admin_ids):
        await query.answer(translate("task_not_owner", lang), show_alert=True)
        return
    capture = _capture(context)
    if capture is None:
        await query.answer(translate("task_not_configured", lang), show_alert=True)
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[1] != "forget" or not parts[2].isdigit():
        await query.answer(translate("memory_usage", lang))
        return
    memory = capture.memory.get(owner_id, int(parts[2]))
    if memory is None or not capture.memory.forget(owner_id, memory.id):
        await query.answer(translate("memory_forget_missing", lang), show_alert=True)
        return
    await query.answer()
    await query.edit_message_text(translate("memory_forgotten", lang, text=memory.content))
