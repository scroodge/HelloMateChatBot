"""Shared incoming text message pipeline."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime

from telegram.ext import Application, ContextTypes

from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_service import AssistantTaskService
from app.services.commitment_extractor import CommitmentExtractor
from app.services.contact_access import ContactAccess, ContactGrant, contact_write, work_is_current
from app.services.contact_facts_service import ContactFactsService
from app.services.draft_service import DraftService
from app.services.event_service import MESSAGE_RECEIVED, EventService
from app.services.memory_service import MemoryService
from app.services.processing_status_service import ProcessingStatusService
from app.services.profile_service import ProfileService
from app.services.reply_debounce_service import ReplyDebounceService
from app.services.reply_decision_service import ReplyDecisionService
from app.services.reply_service import ReplyService
from app.services.risk_routing_service import RiskRoutingService
from app.services.settings_service import SettingsService
from app.services.style_service import StyleService
from app.services.summary_service import SummaryService

logger = logging.getLogger(__name__)


def _maybe_schedule_commitment_extraction(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    owner_id: int,
    contact_user_id: int,
    contact_display_name: str | None,
    text: str,
) -> None:
    """WI-3.8: off by default; the owner's own words never create a task without review."""

    extractor = context.bot_data.get("commitment_extractor")
    assistant_settings = context.bot_data.get("assistant_settings")
    proposals_service = context.bot_data.get("learning_proposals_service")
    task_service = context.bot_data.get("assistant_task_service")
    if not isinstance(extractor, CommitmentExtractor):
        return
    if not isinstance(assistant_settings, AssistantSettings):
        return
    if proposals_service is None or not isinstance(task_service, AssistantTaskService):
        return
    if not assistant_settings.get_bool("assistant_commitment_extraction_enabled", owner_id):
        return
    extractor.schedule_proposal(
        owner_id=owner_id,
        contact_user_id=contact_user_id,
        contact_display_name=contact_display_name,
        text=text,
        now=datetime.now(UTC),
        zone=task_service.owner_zone(owner_id),
        default_time=assistant_settings.get_time("assistant_default_time", owner_id),
        proposals_service=proposals_service,
    )


ReplyFn = Callable[[str], Awaitable[None]]


async def run_draft_task(
    context: ContextTypes.DEFAULT_TYPE, work: Coroutine[None, None, None]
) -> None:
    """Keep ordered Telegram intake free to observe a newer message during inference."""
    app = getattr(context, "application", None)
    if isinstance(app, Application) and app.running:
        app.create_task(work, name="contact-draft")
    else:
        await work


async def handle_incoming_text(
    *,
    contact_user_id: int,
    message_text: str,
    context: ContextTypes.DEFAULT_TYPE,
    reply_fn: ReplyFn,
    sender_is_owner: bool = False,
    contact_display_name: str | None = None,
    reply_mode: str = "suggest",
    reply_context: str | None = None,
    owner_user_id: int | None = None,
    grant: ContactGrant | None = None,
) -> None:
    """Process an incoming text message for a contact.

    Contact messages are debounced so rapid short messages are answered once.
    Owner messages are recorded immediately and flush any pending contact buffer.

    reply_mode controls how AI replies are delivered for contact messages:
    - "auto"    — legacy alias for "suggest"
    - "suggest" — store a draft in the Suggest Inbox (Mini App); nothing is sent
                  to the chat
    - "off"     — skip AI reply entirely
    """

    if grant is None:
        access = context.bot_data.get("contact_access")
        if not isinstance(access, ContactAccess):
            return
        grant = access.discover(contact_user_id, contact_display_name, "direct")
    if grant is None or grant.user_id != contact_user_id:
        return
    debounce_service = context.bot_data.get("reply_debounce_service")
    drafts: DraftService = context.bot_data["draft_service"]
    settings = context.bot_data.get("settings_service")
    status_token = None
    with grant.repository.lock:
        if not grant.current():
            return
        previous = drafts.status.get(contact_user_id)
        if sender_is_owner:
            # Flush still records buffered messages, but the old callback cannot draft.
            drafts.status.cancel(contact_user_id)
        elif reply_mode == "off" or (
            settings and settings.get_business_reply_mode(contact_user_id) == "off"
        ):
            reply_mode = "off"
            drafts.stop(contact_user_id)
        else:
            status_token = drafts.begin(contact_user_id, message_text)

    async def process(text: str, quote: str | None) -> None:
        with grant.bind():
            if not grant.current():
                return
            await _process_incoming_text(
                contact_user_id=contact_user_id,
                message_text=text,
                context=context,
                reply_fn=reply_fn,
                sender_is_owner=sender_is_owner,
                contact_display_name=contact_display_name,
                reply_mode=reply_mode,
                reply_context=quote,
                status_token=status_token,
                owner_user_id=owner_user_id,
            )

    if isinstance(debounce_service, ReplyDebounceService) and debounce_service.enabled:
        if not sender_is_owner:
            if status_token and previous is None:
                # An off/on transition invalidated the buffered turn. Keep it as history
                # without including it in the new request.
                await debounce_service.flush_now(contact_user_id)
            await debounce_service.enqueue(
                contact_user_id,
                message_text,
                reply_context=reply_context,
                on_flush=process,
                approval_id=grant.approval_id,
            )
            return
        await debounce_service.flush_now(contact_user_id)
    await process(message_text, reply_context)


async def _process_incoming_text(
    *,
    contact_user_id: int,
    message_text: str,
    context: ContextTypes.DEFAULT_TYPE,
    reply_fn: ReplyFn,
    sender_is_owner: bool = False,
    contact_display_name: str | None = None,
    reply_mode: str = "suggest",
    reply_context: str | None = None,
    status_token: str | None = None,
    owner_user_id: int | None = None,
) -> None:
    """Record history and route drafts for a (possibly batched) message."""

    settings_service = context.bot_data.get("settings_service")
    memory_service = context.bot_data.get("memory_service")
    profile_service = context.bot_data.get("profile_service")
    reply_service = context.bot_data.get("reply_service")
    event_service = context.bot_data.get("event_service")
    processing_status = context.bot_data.get("processing_status_service")

    if not isinstance(settings_service, SettingsService):
        logger.error("Settings service is not configured")
        if processing_status is not None and status_token is not None:
            processing_status.set_failed(contact_user_id, status_token, "Настройки недоступны")
        return

    with contact_write() as allowed:
        if not allowed:
            return
        if settings_service.get_business_reply_mode(contact_user_id) == "off":
            reply_mode = "off"
        if isinstance(profile_service, ProfileService):
            profile_service.get_or_create_profile(
                contact_user_id,
                display_name=contact_display_name,
            )

        owner_message = None
        if isinstance(memory_service, MemoryService) and message_text:
            if sender_is_owner:
                # Real human reply typed by the owner — feeds style learning.
                owner_message = memory_service.record_assistant_message(
                    contact_user_id, message_text, authored_by="owner"
                )
            else:
                memory_service.record_user_message(contact_user_id, message_text)

        if isinstance(event_service, EventService):
            event_service.record(contact_user_id, MESSAGE_RECEIVED)

        summary_service = context.bot_data.get("summary_service")
        if isinstance(summary_service, SummaryService) and message_text:
            summary_service.schedule_refresh(contact_user_id)

        facts_service = context.bot_data.get("facts_service")
        if isinstance(facts_service, ContactFactsService) and message_text and not sender_is_owner:
            facts_service.schedule_extraction(contact_user_id)

        recall_service = context.bot_data.get("recall_service")
        if recall_service is not None and message_text and not sender_is_owner:
            recall_service.schedule_index(contact_user_id)

        suggestions_service = context.bot_data.get("suggestions_service")

        # Owner replies feed style learning; refresh the profile after an owner message.
        style_service = context.bot_data.get("style_service")
        if isinstance(style_service, StyleService) and message_text and sender_is_owner:
            style_service.schedule_refresh(contact_user_id)

        if sender_is_owner:
            pairing_service = context.bot_data.get("owner_reply_pairing_service")
            pair = None
            if pairing_service is not None and owner_message is not None:
                pair = pairing_service.observe_owner_reply(owner_message)
            if suggestions_service is not None and pair is None:
                suggestions_service.supersede_pending(contact_user_id)
            if owner_user_id is not None and owner_message is not None:
                _maybe_schedule_commitment_extraction(
                    context,
                    owner_id=owner_user_id,
                    contact_user_id=contact_user_id,
                    contact_display_name=contact_display_name,
                    text=owner_message.content,
                )
            return

        if status_token and not processing_status.is_current(contact_user_id, status_token):
            return

        reply_decision_service = context.bot_data.get("reply_decision_service")
        if isinstance(reply_decision_service, ReplyDecisionService):
            decision = reply_decision_service.record(
                contact_user_id,
                message_text,
                reply_mode,
                has_context=bool(reply_context),
            )
            risk_routing_service = context.bot_data.get("risk_routing_service")
            if decision is not None and isinstance(risk_routing_service, RiskRoutingService):
                reply_mode = risk_routing_service.route_mode(contact_user_id, reply_mode, decision)

    work = _deliver_ai_reply(
        contact_user_id=contact_user_id,
        message_text=message_text,
        reply_service=reply_service,
        reply_fn=reply_fn,
        reply_mode=reply_mode,
        settings_service=settings_service,
        event_service=event_service,
        suggestions_service=suggestions_service,
        reply_context=reply_context,
        processing_status=processing_status,
        status_token=status_token,
    )
    await run_draft_task(context, work)


async def _deliver_ai_reply(
    *,
    contact_user_id: int,
    message_text: str,
    reply_service: ReplyService | None,
    reply_fn: ReplyFn | None = None,
    reply_mode: str,
    event_service: EventService | None = None,
    inbox_message: str | None = None,
    suggestions_service: object | None = None,
    settings_service: SettingsService | None = None,
    reply_context: str | None = None,
    processing_status: ProcessingStatusService | None = None,
    status_token: str | None = None,
) -> None:
    """Route AI output to the inbox or skip it; never send it to a contact."""

    logger.info(
        "deliver_ai_reply contact=%s mode=%s has_reply_service=%s",
        contact_user_id,
        reply_mode,
        isinstance(reply_service, ReplyService),
    )

    if reply_mode == "off":
        if processing_status is not None and status_token is not None:
            processing_status.clear(contact_user_id, status_token)
        return

    if not isinstance(reply_service, ReplyService):
        if processing_status is not None and status_token is not None:
            processing_status.set_failed(
                contact_user_id, status_token, "AI replies are unavailable"
            )
        return

    if processing_status is not None and status_token is not None:
        if not processing_status.set_generating(contact_user_id, status_token):
            return

    # ``auto`` can exist in older stored settings or in an old queued event.
    # Treat it as a draft request so no path sends in the owner's name.
    if reply_mode == "auto":
        reply_mode = "suggest"

    if reply_mode == "suggest":
        # Suggest mode never writes to the chat: the draft is stored in the
        # Suggest Inbox (Mini App) only. No DM, no message to the contact.
        if not work_is_current():
            return
        draft = await reply_service.draft_reply(
            contact_user_id, message_text, reply_context=reply_context
        )
        with contact_write() as allowed:
            if processing_status is not None and status_token is not None:
                if not processing_status.is_current(contact_user_id, status_token):
                    return
            if not allowed or (
                settings_service
                and settings_service.get_business_reply_mode(contact_user_id) == "off"
            ):
                if processing_status is not None and status_token is not None:
                    processing_status.clear(contact_user_id, status_token)
                return
            saved = None
            if draft and suggestions_service is not None:
                saved = suggestions_service.record(
                    contact_user_id, inbox_message or message_text, draft
                )
            if saved is not None:
                logger.info("Draft stored for contact=%s", contact_user_id)
                if processing_status is not None and status_token is not None:
                    processing_status.clear(contact_user_id, status_token)
            elif processing_status is not None and status_token is not None:
                processing_status.set_failed(
                    contact_user_id, status_token, "Не удалось создать черновик"
                )
        return

    logger.warning(
        "Unknown reply mode %r for contact %s; no draft created", reply_mode, contact_user_id
    )
    if processing_status is not None and status_token is not None:
        processing_status.set_failed(contact_user_id, status_token, "Неизвестный режим ответа")
