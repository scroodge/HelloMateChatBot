"""Owner commands ``/status`` and ``/repair`` (WI-2.1).

Owner-only, private chat only; Telegram Business updates are ignored. The handlers only
translate and render what ``AssistantDiagnostics`` returns.
"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from app.auth.admin import require_admin
from app.handlers.helpers import get_language, is_business_update
from app.i18n import translate
from app.services.assistant_diagnostics import AssistantDiagnostics
from app.services.assistant_reembed_service import AssistantReembedService

logger = logging.getLogger(__name__)

_ICONS = {"ok": "✅", "warn": "⚠️", "fail": "❌", "info": "ℹ️"}


def _diagnostics(context: ContextTypes.DEFAULT_TYPE) -> AssistantDiagnostics | None:
    service = context.bot_data.get("assistant_diagnostics")
    return service if isinstance(service, AssistantDiagnostics) else None


async def _guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if update.effective_message is None or update.effective_user is None:
        return False
    if is_business_update(update):
        return False
    return await require_admin(update, context)


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/status``: a read-only health report."""

    if not await _guard(update, context):
        return
    lang = get_language(update, context)
    message = update.effective_message
    service = _diagnostics(context)
    if service is None:
        await message.reply_text(translate("task_not_configured", lang))
        return
    try:
        checks = await service.status(update.effective_user.id)
    except Exception:
        logger.exception("Status report failed")
        await message.reply_text(translate("assistant.status.failed", lang))
        return
    lines = [translate("assistant.status.title", lang)]
    for check in checks:
        label = translate(f"assistant.status.label.{check.name}", lang)
        detail = translate(f"assistant.status.detail.{check.key}", lang, **check.params)
        lines.append(f"{_ICONS[check.level]} {label}: {detail}")
    await message.reply_text("\n".join(lines))


async def repair_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ``/repair``: safe, idempotent fixes only; never edits user data."""

    if not await _guard(update, context):
        return
    lang = get_language(update, context)
    message = update.effective_message
    if context.args and context.args[0].lower() == "reembed":
        await _repair_reembed(update, context)
        return
    service = _diagnostics(context)
    if service is None:
        await message.reply_text(translate("task_not_configured", lang))
        return
    try:
        actions = service.repair(update.effective_user.id)
    except Exception:
        logger.exception("Repair failed")
        await message.reply_text(translate("assistant.status.failed", lang))
        return
    lines = [translate("assistant.status.repair_title", lang)]
    for action in actions:
        detail = translate(f"assistant.status.detail.{action.key}", lang, **action.params)
        lines.append(f"{_ICONS[action.level]} {detail}")
    await message.reply_text("\n".join(lines))


async def _repair_reembed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/repair reembed``: enqueue durable jobs that re-embed recall and memory vectors.

    Cheap and instant: it only enqueues (idempotently, by model + starting point); the actual
    embedding calls run later in the API/worker process, batch by batch.
    """

    lang = get_language(update, context)
    message = update.effective_message
    diagnostics = _diagnostics(context)
    reembed = context.bot_data.get("assistant_reembed_service")
    if diagnostics is None or not isinstance(reembed, AssistantReembedService):
        await message.reply_text(translate("task_not_configured", lang))
        return
    try:
        reembed.start(diagnostics.embedding_model)
    except Exception:
        logger.exception("Could not enqueue the re-embed sweep")
        await message.reply_text(translate("assistant.status.failed", lang))
        return
    await message.reply_text(
        translate("assistant.status.reembed_started", lang, model=diagnostics.embedding_model)
    )
