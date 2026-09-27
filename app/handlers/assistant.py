"""Owner personal-assistant command: /assistant.

Owner-only. Lets the owner run named assistant personas (e.g. an English
teacher) in the direct bot chat, with isolated persistent memory per profile.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from io import BytesIO

from telegram import Update
from telegram.ext import ContextTypes

from app.auth.admin import require_admin
from app.handlers.helpers import is_business_update
from app.services.assistant_data_service import AssistantDataService, to_json
from app.services.assistant_directive_service import AssistantDirectiveService, DirectiveError
from app.services.assistant_service import AssistantService

logger = logging.getLogger(__name__)

_HELP = (
    "🤖 Личный ассистент (только для тебя)\n\n"
    "/assistant new <имя> | <персона> — создать/изменить профиль и включить\n"
    "/assistant use <имя> — переключиться на профиль (включить)\n"
    "/assistant off — выключить ассистента\n"
    "/assistant list — список профилей\n"
    "/assistant reset — очистить историю активного профиля\n"
    "/assistant del <имя> — удалить профиль\n"
    "/assistant directive add <текст> — добавить постоянную инструкцию активному профилю\n"
    "/assistant directive list — список инструкций активного профиля\n"
    "/assistant directive del <номер> — удалить инструкцию\n"
    "/assistant export — выгрузить все данные ассистента файлом\n"
    "/assistant wipe — очистить задачи, память, директивы, журнал и историю (профили останутся)\n\n"
    "Пример:\n"
    "/assistant new english | Ты учитель английского. Общайся по-английски, "
    "мягко исправляй мои ошибки и давай примеры."
)


def _status_line(svc: AssistantService, owner_id: int) -> str:
    active = svc.active_profile(owner_id)
    profiles = svc.list_profiles(owner_id)
    names = ", ".join(p.name for p in profiles) or "нет"
    if active is not None:
        state = f"включён — профиль «{active.name}»"
    else:
        state = "выключен"
    return f"Статус: {state}\nПрофили: {names}"


async def assistant_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /assistant <subcommand>."""
    if update.effective_message is None or update.effective_user is None:
        return
    if is_business_update(update):
        return
    if not await require_admin(update, context):
        return

    svc = context.bot_data.get("assistant_service")
    if not isinstance(svc, AssistantService):
        await update.effective_message.reply_text("Ассистент не сконфигурирован.")
        return

    owner_id = update.effective_user.id
    raw = update.effective_message.text or ""
    parts = raw.split(maxsplit=1)
    body = parts[1].strip() if len(parts) > 1 else ""

    if not body:
        await update.effective_message.reply_text(_status_line(svc, owner_id) + "\n\n" + _HELP)
        return

    sub_parts = body.split(maxsplit=1)
    sub = sub_parts[0].lower()
    arg = sub_parts[1].strip() if len(sub_parts) > 1 else ""

    if sub == "list":
        await update.effective_message.reply_text(_status_line(svc, owner_id))
        return

    if sub == "off":
        svc.set_active(owner_id, None)
        await update.effective_message.reply_text("🤖 Ассистент выключен.")
        return

    if sub == "reset":
        ok = svc.reset_history(owner_id)
        await update.effective_message.reply_text(
            "🧹 История активного профиля очищена." if ok else "Нет активного профиля."
        )
        return

    if sub == "use":
        if not arg:
            await update.effective_message.reply_text("Укажи имя: /assistant use <имя>")
            return
        profile = svc.activate_by_name(owner_id, arg)
        if profile is None:
            await update.effective_message.reply_text(f"Профиль «{arg}» не найден.")
            return
        await update.effective_message.reply_text(
            f"🤖 Включён профиль «{profile.name}». Пиши — отвечаю как ассистент."
        )
        return

    if sub == "del":
        if not arg:
            await update.effective_message.reply_text("Укажи имя: /assistant del <имя>")
            return
        ok = svc.delete(owner_id, arg)
        await update.effective_message.reply_text(
            f"🗑 Профиль «{arg}» удалён." if ok else f"Профиль «{arg}» не найден."
        )
        return

    if sub == "directive":
        await _directive_command(update, context, svc, owner_id, arg)
        return

    if sub == "export":
        await _export_command(update, context, owner_id)
        return

    if sub == "wipe":
        await _wipe_command(update, context, owner_id, arg)
        return

    if sub == "new":
        if "|" not in arg:
            await update.effective_message.reply_text("Формат: /assistant new <имя> | <персона>")
            return
        name, persona = (s.strip() for s in arg.split("|", 1))
        try:
            profile = svc.create_or_update(owner_id, name, persona)
        except ValueError as exc:
            await update.effective_message.reply_text(f"Ошибка: {exc}")
            return
        if profile.id is not None:
            svc.set_active(owner_id, profile.id)
        await update.effective_message.reply_text(
            f"✅ Профиль «{profile.name}» сохранён и включён. Пиши — отвечаю как ассистент."
        )
        return

    # Unknown subcommand → show help.
    await update.effective_message.reply_text(_status_line(svc, owner_id) + "\n\n" + _HELP)


async def _directive_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    svc: AssistantService,
    owner_id: int,
    arg: str,
) -> None:
    """``/assistant directive add|list|del ...``, scoped to the active profile."""

    message = update.effective_message
    directive_service = context.bot_data.get("assistant_directive_service")
    if not isinstance(directive_service, AssistantDirectiveService):
        await message.reply_text("Директивы не сконфигурированы.")
        return
    profile = svc.active_profile(owner_id)
    if profile is None or profile.id is None:
        await message.reply_text("Сначала включи профиль: /assistant use <имя>")
        return

    action, _, rest = arg.partition(" ")
    action, rest = action.lower(), rest.strip()

    if action == "list":
        items = directive_service.list_for_profile(owner_id, profile.id)
        if not items:
            await message.reply_text(f"У профиля «{profile.name}» пока нет директив.")
            return
        lines = [f"#{d.id} {d.content}" for d in items]
        await message.reply_text(f"Директивы профиля «{profile.name}»:\n" + "\n".join(lines))
        return

    if action == "add":
        if not rest:
            await message.reply_text("Укажи текст: /assistant directive add <текст>")
            return
        try:
            directive = directive_service.add(owner_id, profile.id, rest)
        except DirectiveError as exc:
            await message.reply_text(f"Ошибка: {exc}")
            return
        await message.reply_text(f"✅ Добавлено (#{directive.id}): {directive.content}")
        return

    if action == "del":
        if not rest.isdigit():
            await message.reply_text("Укажи номер: /assistant directive del <номер>")
            return
        ok = directive_service.delete(owner_id, int(rest))
        await message.reply_text("🗑 Удалено." if ok else "Такой директивы нет.")
        return

    await message.reply_text("Использование: /assistant directive add <текст> | list | del <номер>")


def _data_service(context: ContextTypes.DEFAULT_TYPE) -> AssistantDataService | None:
    service = context.bot_data.get("assistant_data_service")
    return service if isinstance(service, AssistantDataService) else None


async def _export_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE, owner_id: int
) -> None:
    """``/assistant export``: every profile, task, memory, directive and history as one file."""

    message = update.effective_message
    data_service = _data_service(context)
    if data_service is None:
        await message.reply_text("Экспорт не сконфигурирован.")
        return
    try:
        content = to_json(data_service.export(owner_id))
    except Exception:
        logger.exception("Assistant export failed for owner %s", owner_id)
        await message.reply_text("Не получилось собрать экспорт. Попробуйте позже.")
        return
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    document = BytesIO(content)
    document.name = f"assistant_export_{stamp}.json"
    await context.bot.send_document(
        chat_id=update.effective_chat.id,
        document=document,
        filename=document.name,
        caption="📦 Экспорт данных ассистента",
    )


async def _wipe_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE, owner_id: int, arg: str
) -> None:
    """``/assistant wipe`` (warns) and ``/assistant wipe confirm`` (actually deletes)."""

    message = update.effective_message
    data_service = _data_service(context)
    if data_service is None:
        await message.reply_text("Очистка данных не сконфигурирована.")
        return
    if arg.strip().lower() != "confirm":
        await message.reply_text(
            "⚠️ Это удалит задачи, память, директивы, журнал действий и историю переписки во "
            "всех профилях ассистента. Сами профили и их персоны останутся.\n"
            "Чтобы подтвердить: /assistant wipe confirm"
        )
        return
    summary = data_service.wipe(owner_id)
    await message.reply_text(
        "🧹 Готово.\n"
        f"Задач удалено: {summary.tasks}\n"
        f"Воспоминаний удалено: {summary.memories}\n"
        f"Директив удалено: {summary.directives}\n"
        f"Записей журнала удалено: {summary.action_log}\n"
        f"Записей истории задач удалено: {summary.task_runs}\n"
        f"История переписки очищена в профилях: {summary.profiles_reset}"
    )
