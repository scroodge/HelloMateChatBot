"""Private text message handlers."""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from app.auth.admin import is_admin
from app.handlers.helpers import is_business_update
from app.handlers.incoming import handle_incoming_text
from app.handlers.memory import handle_explicit_remember, schedule_auto_capture
from app.handlers.tasks import consume_pending_input, handle_free_form_task, handle_trigger_text
from app.services.assistant_service import AssistantService
from app.services.contact_access import ContactAccess
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)


async def private_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle private text messages sent directly to the bot."""

    if update.effective_chat is None or update.effective_chat.type != "private":
        return
    if update.effective_user is None or update.effective_message is None:
        return
    if is_business_update(update):
        return

    user_id = update.effective_user.id
    grant = None
    access = context.bot_data.get("contact_access")
    if isinstance(access, ContactAccess) and user_id not in access.owners:
        grant = access.discover(user_id, update.effective_user.full_name, "direct")
        if grant is None:
            return
    message_text = update.effective_message.text or ""

    # A pending task question ("when?", "what?", "edit") takes the owner's next message before
    # any assistant or contact routing, so an answer never reaches the contact pipeline.
    if await consume_pending_input(update, context):
        return

    # Owner task phrases ("напомни …", "remind me …", "задача: …") start task capture. No LLM,
    # and independent of the assistant profile and of ai_replies_enabled.
    if await handle_trigger_text(update, context):
        return

    # "запомни ..." in an active assistant chat stores a permanent memory, no model involved.
    # It goes before free-form task detection: "запомни, что завтра у Вари праздник" is a fact.
    if await handle_explicit_remember(update, context):
        return

    # In an active assistant chat a free-form message may still be a task ("завтра в 9 ..."):
    # the model only recognizes it, the grammar resolves the time, the owner confirms.
    if await handle_free_form_task(update, context):
        return

    # Owner personal-assistant mode: when the owner has an active assistant
    # profile, their direct messages are answered by that assistant (isolated
    # memory), bypassing the contact pipeline entirely.
    admin_user_ids = context.bot_data.get("admin_user_ids", set())
    assistant_service = context.bot_data.get("assistant_service")
    if (
        isinstance(admin_user_ids, set)
        and is_admin(user_id, admin_user_ids)
        and isinstance(assistant_service, AssistantService)
        and assistant_service.is_active(user_id)
        and message_text
    ):
        reply = await assistant_service.reply(user_id, message_text)
        if reply:
            await update.effective_message.reply_text(reply)
            # After the answer, in the background: the owner never waits for the memory filter.
            schedule_auto_capture(update, context, message_text)
        return

    # Respect the contact's reply mode here too. The default is "suggest", so
    # the bot only stores a draft in the Suggest Inbox and never answers a
    # contact on its own.
    settings_service = context.bot_data.get("settings_service")
    reply_mode = "suggest"
    if isinstance(settings_service, SettingsService):
        reply_mode = settings_service.get_business_reply_mode(user_id)

    async def reply_fn(text: str) -> None:
        await update.effective_message.reply_text(text)

    await handle_incoming_text(
        grant=grant,
        contact_user_id=user_id,
        message_text=message_text,
        context=context,
        reply_fn=reply_fn,
        sender_is_owner=False,
        contact_display_name=update.effective_user.full_name or None,
        reply_mode=reply_mode,
    )
