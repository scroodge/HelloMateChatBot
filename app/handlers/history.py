"""Owner assistant history: ``/history search <query>`` and ``/history expand <id>`` (WI-1.4).

Owner-only, private chat only, and only while an assistant profile is active (each profile has
its own isolated archive). Search and expand are read-only and never touch a contact's history:
``AssistantHistoryService`` refuses any key that is not this owner's active assistant key.
"""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from app.auth.admin import require_admin
from app.handlers.helpers import get_language, is_business_update
from app.i18n import translate
from app.models.memory import ConversationMessage
from app.services.assistant_history_service import AssistantHistoryService
from app.services.assistant_service import AssistantService
from app.services.assistant_task_service import AssistantTaskService
from app.services.assistant_time_grammar import format_local

MAX_PREVIEW_CHARS = 160
MAX_RESULTS_SHOWN = 5


def _services(
    context: ContextTypes.DEFAULT_TYPE,
) -> tuple[AssistantHistoryService, AssistantService] | None:
    history = context.bot_data.get("assistant_history_service")
    assistant = context.bot_data.get("assistant_service")
    if isinstance(history, AssistantHistoryService) and isinstance(assistant, AssistantService):
        return history, assistant
    return None


def _preview(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= MAX_PREVIEW_CHARS else flat[: MAX_PREVIEW_CHARS - 1] + "…"


def _when(
    message: ConversationMessage, context: ContextTypes.DEFAULT_TYPE, owner_id: int, lang: str
) -> str:
    tasks = context.bot_data.get("assistant_task_service")
    if not isinstance(tasks, AssistantTaskService):
        return message.created_at.isoformat()
    zone = tasks.owner_zone(owner_id)
    return format_local(message.created_at, zone, lang, tasks.clock.now())


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/history search <query>`` or ``/history expand <id>``."""

    if update.effective_message is None or update.effective_user is None:
        return
    if update.effective_chat is None or update.effective_chat.type != "private":
        return
    if is_business_update(update):
        return
    if not await require_admin(update, context):
        return

    lang = get_language(update, context)
    message = update.effective_message
    owner_id = update.effective_user.id
    services = _services(context)
    if services is None:
        await message.reply_text(translate("task_not_configured", lang))
        return
    history, assistant = services
    profile = assistant.active_profile(owner_id)
    if profile is None or profile.id is None:
        await message.reply_text(translate("history_no_active_profile", lang))
        return
    key = AssistantService.memory_key(profile.id)

    args = context.args or []
    if len(args) >= 2 and args[0].lower() == "search":
        query = " ".join(args[1:])
        hits = await history.search(key, query)
        if not hits:
            await message.reply_text(translate("history_search_empty", lang, query=query))
            return
        lines = [translate("history_search_title", lang, query=query)]
        for hit in hits[:MAX_RESULTS_SHOWN]:
            when = _when(hit.message, context, owner_id, lang)
            lines.append(
                translate(
                    "history_search_line",
                    lang,
                    id=hit.message.id,
                    when=when,
                    text=_preview(hit.message.content),
                )
            )
        lines.append(translate("history_search_hint", lang))
        await message.reply_text("\n".join(lines))
        return

    if len(args) == 2 and args[0].lower() == "expand" and args[1].isdigit():
        around = history.expand(key, int(args[1]))
        if not around:
            await message.reply_text(translate("history_expand_missing", lang))
            return
        lines = [translate("history_expand_title", lang, id=args[1])]
        for item in around:
            marker = "» " if item.id == int(args[1]) else "- "
            when = _when(item, context, owner_id, lang)
            lines.append(f"{marker}{when}: {_preview(item.content)}")
        await message.reply_text("\n".join(lines))
        return

    await message.reply_text(translate("history_usage", lang))
