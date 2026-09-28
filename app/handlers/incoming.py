"""Shared incoming text message pipeline."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from telegram.ext import ContextTypes

from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_service import AssistantTaskService
from app.services.commitment_extractor import CommitmentExtractor
from app.services.contact_facts_service import ContactFactsService
from app.services.conversation_starter_service import ConversationStarterService
from app.services.event_service import (
    GREETING_SENT,
    MESSAGE_RECEIVED,
    EventService,
)
from app.services.greeting_rules_service import GreetingRulesService
from app.services.greeting_service import GreetingService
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
) -> None:
    """Process an incoming text message for a contact.

    Contact messages are debounced so rapid short messages are answered once.
    Owner messages are recorded immediately and flush any pending contact buffer.

    reply_mode controls how AI replies are delivered for contact messages:
    - "auto"    — reply directly via reply_fn (default, used for direct bot chat)
    - "suggest" — store a draft in the Suggest Inbox (Mini App); nothing is sent
                  to the chat
    - "off"     — skip AI reply entirely
    """

    debounce_service = context.bot_data.get("reply_debounce_service")
    processing_status = context.bot_data.get("processing_status_service")
    status_token = None
    if not sender_is_owner and isinstance(processing_status, ProcessingStatusService):
        status_token = processing_status.begin(contact_user_id, message_text)
    if isinstance(debounce_service, ReplyDebounceService) and debounce_service.enabled:
        if sender_is_owner:
            await debounce_service.flush_now(contact_user_id)
            await _process_incoming_text(
                contact_user_id=contact_user_id,
                message_text=message_text,
                context=context,
                reply_fn=reply_fn,
                sender_is_owner=True,
                contact_display_name=contact_display_name,
                reply_mode=reply_mode,
                reply_context=reply_context,
                owner_user_id=owner_user_id,
            )
            return

        async def on_flush(combined_text: str, combined_reply_context: str | None) -> None:
            await _process_incoming_text(
                contact_user_id=contact_user_id,
                message_text=combined_text,
                context=context,
                reply_fn=reply_fn,
                sender_is_owner=False,
                contact_display_name=contact_display_name,
                reply_mode=reply_mode,
                reply_context=combined_reply_context,
                status_token=status_token,
            )

        await debounce_service.enqueue(
            contact_user_id,
            message_text,
            reply_context=reply_context,
            on_flush=on_flush,
        )
        return

    await _process_incoming_text(
        contact_user_id=contact_user_id,
        message_text=message_text,
        context=context,
        reply_fn=reply_fn,
        sender_is_owner=sender_is_owner,
        contact_display_name=contact_display_name,
        reply_mode=reply_mode,
        reply_context=reply_context,
        status_token=status_token,
        owner_user_id=owner_user_id,
    )


async def _process_incoming_text(
    *,
    contact_user_id: int,
    message_text: str,
    context: ContextTypes.DEFAULT_TYPE,
    reply_fn: ReplyFn,
    sender_is_owner: bool = False,
    contact_display_name: str | None = None,
    reply_mode: str = "auto",
    reply_context: str | None = None,
    status_token: str | None = None,
    owner_user_id: int | None = None,
) -> None:
    """Run greeting / memory / AI logic for a (possibly batched) message."""

    greeting_service = context.bot_data.get("greeting_service")
    greeting_rules_service = context.bot_data.get("greeting_rules_service")
    settings_service = context.bot_data.get("settings_service")
    starter_service = context.bot_data.get("starter_service")
    memory_service = context.bot_data.get("memory_service")
    profile_service = context.bot_data.get("profile_service")
    reply_service = context.bot_data.get("reply_service")
    event_service = context.bot_data.get("event_service")
    greeting_text = context.bot_data.get("greeting_text", "")
    timezone = context.bot_data.get("timezone")
    processing_status = context.bot_data.get("processing_status_service")

    if not isinstance(settings_service, SettingsService):
        logger.error("Settings service is not configured")
        if processing_status is not None and status_token is not None:
            processing_status.set_failed(contact_user_id, status_token, "Настройки недоступны")
        return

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
        if pairing_service is not None and owner_message is not None:
            pairing_service.observe_owner_reply(owner_message)
        if owner_user_id is not None and owner_message is not None:
            _maybe_schedule_commitment_extraction(
                context,
                owner_id=owner_user_id,
                contact_user_id=contact_user_id,
                contact_display_name=contact_display_name,
                text=owner_message.content,
            )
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

    if not isinstance(greeting_service, GreetingService):
        logger.error("Greeting service is not configured")
        if processing_status is not None and status_token is not None:
            processing_status.set_failed(contact_user_id, status_token, "Сервис ответов недоступен")
        return
    if not isinstance(greeting_text, str):
        logger.error("Greeting text is not configured")
        if processing_status is not None and status_token is not None:
            processing_status.set_failed(
                contact_user_id, status_token, "Текст приветствия недоступен"
            )
        return

    # A greeting is an automatic message to the contact. Outside "auto" mode the
    # bot must never write to the contact on its own, so suppress greetings in
    # suggest/off and route straight to the (mode-aware) reply delivery.
    if reply_mode != "auto" or not settings_service.is_greeting_enabled(contact_user_id):
        await _deliver_ai_reply(
            contact_user_id=contact_user_id,
            message_text=message_text,
            reply_service=reply_service,
            reply_fn=reply_fn,
            reply_mode=reply_mode,
            event_service=event_service,
            suggestions_service=suggestions_service,
            reply_context=reply_context,
            processing_status=processing_status,
            status_token=status_token,
        )
        return

    sent_greeting = False
    now = datetime.now(tz=timezone) if timezone is not None else datetime.now()

    has_rules = isinstance(
        greeting_rules_service, GreetingRulesService
    ) and greeting_rules_service.has_rules(contact_user_id)
    if has_rules:
        due_rules = greeting_rules_service.get_due_rules(contact_user_id, now, require_hour=False)
        if due_rules:
            rule = due_rules[0]
            await reply_fn(rule.text)
            if isinstance(memory_service, MemoryService):
                memory_service.record_assistant_message(contact_user_id, rule.text)
            greeting_rules_service.mark_sent(rule.id, now.date())
            sent_greeting = True
            if isinstance(event_service, EventService):
                event_service.record(contact_user_id, GREETING_SENT)
    else:
        user_settings = settings_service.get_user_settings(contact_user_id)
        starters = (
            starter_service if isinstance(starter_service, ConversationStarterService) else None
        )
        if greeting_service.should_send_greeting(contact_user_id, user_settings, now=now):
            text = settings_service.resolve_greeting_text(
                contact_user_id,
                greeting_text,
                starters,
            )

            await reply_fn(text)
            if isinstance(memory_service, MemoryService):
                memory_service.record_assistant_message(contact_user_id, text)
            sent_greeting = True
            if isinstance(event_service, EventService):
                event_service.record(contact_user_id, GREETING_SENT)

    if sent_greeting:
        if processing_status is not None and status_token is not None:
            processing_status.clear(contact_user_id, status_token)
        return

    await _deliver_ai_reply(
        contact_user_id=contact_user_id,
        message_text=message_text,
        reply_service=reply_service,
        reply_fn=reply_fn,
        reply_mode=reply_mode,
        event_service=event_service,
        suggestions_service=suggestions_service,
        reply_context=reply_context,
        processing_status=processing_status,
        status_token=status_token,
    )


async def _deliver_ai_reply(
    *,
    contact_user_id: int,
    message_text: str,
    reply_service: ReplyService | None,
    reply_fn: ReplyFn,
    reply_mode: str,
    event_service: EventService | None,
    suggestions_service: object | None = None,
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
        processing_status.set_generating(contact_user_id, status_token)

    # ``auto`` can exist in older stored settings or in an old queued event.
    # Treat it as a draft request so no path sends in the owner's name.
    if reply_mode == "auto":
        reply_mode = "suggest"

    if reply_mode == "suggest":
        # Suggest mode never writes to the chat: the draft is stored in the
        # Suggest Inbox (Mini App) only. No DM, no message to the contact.
        draft = await reply_service.draft_reply(
            contact_user_id, message_text, reply_context=reply_context
        )
        logger.info(
            "suggest draft for contact=%s: %s",
            contact_user_id,
            "stored" if draft else "None",
        )
        if draft and suggestions_service is not None:
            suggestions_service.record(contact_user_id, message_text, draft)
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
