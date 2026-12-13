"""Private and Business voice messages share the same contact policy."""

from __future__ import annotations

import logging

from telegram import Message, Update
from telegram.ext import ContextTypes

from app.handlers.helpers import is_business_update
from app.handlers.incoming import _deliver_ai_reply, run_draft_task
from app.services.contact_access import ContactAccess, ContactGrant, contact_write
from app.services.draft_service import DraftService
from app.services.memory_service import MemoryService
from app.services.reply_debounce_service import ReplyDebounceService
from app.services.reply_service import ReplyService
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)


async def private_voice_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_chat.type != "private":
        return
    user, message = update.effective_user, update.effective_message
    if user is None or message is None or message.voice is None or is_business_update(update):
        return
    access = context.bot_data.get("contact_access")
    if not isinstance(access, ContactAccess):
        return
    grant = access.discover(user.id, user.full_name, "direct")
    if grant:
        await handle_contact_voice(message, context, grant)


async def handle_contact_voice(
    message: Message, context: ContextTypes.DEFAULT_TYPE, grant: ContactGrant
) -> None:
    user_id = grant.user_id
    replies = context.bot_data.get("reply_service")
    settings = context.bot_data.get("settings_service")
    drafts: DraftService = context.bot_data["draft_service"]
    if not isinstance(replies, ReplyService) or not isinstance(settings, SettingsService):
        return

    with grant.repository.lock:
        if not grant.current() or settings.get_business_reply_mode(user_id) != "suggest":
            return
        token = drafts.begin(user_id, "🎤 Голосовое сообщение")

    debounce = context.bot_data.get("reply_debounce_service")
    if isinstance(debounce, ReplyDebounceService):
        await debounce.flush_now(user_id)
    memory = context.bot_data.get("memory_service")

    def enabled() -> bool:
        return (
            drafts.status.is_current(user_id, token)
            and grant.current()
            and settings.get_business_reply_mode(user_id) == "suggest"
        )

    async def transcribe() -> str | None:
        if not enabled():
            return None
        voice_file = await message.voice.get_file()
        if not enabled():
            return None
        audio = bytes(await voice_file.download_as_bytearray())
        if not enabled():
            return None
        return await replies.transcribe_voice(context.bot_data.get("llm_provider"), audio)

    # Keep transcription and history in arrival order. Only draft generation can
    # run out of order without dropping an earlier voice message from memory.
    with grant.bind():
        try:
            text = await transcribe()
            with contact_write() as allowed:
                if not allowed or not enabled() or not text:
                    drafts.status.clear(user_id, token)
                    return
                if isinstance(memory, MemoryService):
                    memory.record_user_message(user_id, text)
            work = _deliver_ai_reply(
                contact_user_id=user_id,
                message_text=text,
                inbox_message=f"🎤 {text}",
                reply_service=replies,
                reply_mode="suggest",
                suggestions_service=drafts.inbox,
                settings_service=settings,
                processing_status=drafts.status,
                status_token=token,
            )
            await run_draft_task(context, work)
        except Exception as exc:
            drafts.status.clear(user_id, token)
            logger.error("Voice processing failed for contact %s (%s)", user_id, type(exc).__name__)
