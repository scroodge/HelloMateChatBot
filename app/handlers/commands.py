"""Command handlers for HelloMate."""

from __future__ import annotations

from contextlib import nullcontext

from telegram import Update, WebAppInfo
from telegram.ext import ApplicationHandlerStop, ContextTypes

from app.handlers.helpers import get_language, reply
from app.handlers.memory import remember_for_assistant
from app.i18n import supported_languages, translate
from app.services.contact_access import ContactAccess
from app.services.profile_service import ProfileService
from app.services.rag_service import RAGService
from app.services.settings_service import SettingsService


async def guard_contact_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Stop direct commands before they can create profiles, mood notes or RAG documents."""
    user = update.effective_user
    if user is None or user.id in context.bot_data.get("admin_user_ids", set()):
        return
    access = context.bot_data.get("contact_access")
    command = (update.effective_message.text or "").split(maxsplit=1)[0].split("@")[0]
    source = "start" if command == "/start" else "direct"
    if not isinstance(access, ContactAccess):
        raise ApplicationHandlerStop
    grant = access.discover(user.id, user.full_name, source)
    if grant is None:
        raise ApplicationHandlerStop
    # CallbackContext is shared only by the handlers of this update.
    context.contact_grant = grant


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start."""

    if update.effective_chat is None or update.effective_chat.type != "private":
        return
    if update.effective_message is None or update.effective_user is None:
        return

    user = update.effective_user
    if user.id not in context.bot_data.get("admin_user_ids", set()):
        access = context.bot_data.get("contact_access")
        if isinstance(access, ContactAccess):
            access.discover(user.id, user.full_name, "start")
        return

    profile_service = context.bot_data.get("profile_service")
    if isinstance(profile_service, ProfileService):
        display_name = update.effective_user.full_name or None
        profile_service.get_or_create_profile(update.effective_user.id, display_name=display_name)

    await reply(update, "start_message", context)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /help."""

    if update.effective_chat is None or update.effective_chat.type != "private":
        return
    if update.effective_message is None:
        return

    await reply(update, "help_message", context)


async def about(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /about."""

    if update.effective_chat is None or update.effective_chat.type != "private":
        return
    if update.effective_message is None:
        return

    await reply(update, "about_message", context)


async def lang_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /lang."""

    if update.effective_chat is None or update.effective_chat.type != "private":
        return
    if update.effective_message is None or update.effective_user is None:
        return

    settings_service = context.bot_data.get("settings_service")
    if not isinstance(settings_service, SettingsService):
        return

    language = get_language(update, context)
    if not context.args:
        await update.effective_message.reply_text(translate("lang_usage", language))
        return

    requested = context.args[0].strip().lower()
    if requested not in supported_languages():
        await update.effective_message.reply_text(
            translate(
                "lang_invalid",
                language,
                languages=", ".join(supported_languages()),
            )
        )
        return

    settings_service.set_language(update.effective_user.id, requested)
    await update.effective_message.reply_text(
        translate("lang_updated", requested, language=requested)
    )


async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /profile."""

    if update.effective_chat is None or update.effective_chat.type != "private":
        return
    if update.effective_message is None or update.effective_user is None:
        return

    profile_service = context.bot_data.get("profile_service")
    if not isinstance(profile_service, ProfileService):
        return

    language = get_language(update, context)
    profile = profile_service.get_or_create_profile(
        update.effective_user.id,
        display_name=update.effective_user.full_name or None,
    )
    await update.effective_message.reply_text(
        "\n".join(
            [
                translate("profile_title", language),
                translate(
                    "profile_name",
                    language,
                    name=profile.display_name or update.effective_user.full_name,
                ),
                translate(
                    "profile_timezone",
                    language,
                    timezone=profile_service.effective_timezone(update.effective_user.id),
                ),
                translate(
                    "profile_created",
                    language,
                    created_at=profile.created_at.strftime("%Y-%m-%d"),
                ),
            ]
        )
    )


async def setname_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /setname."""

    if update.effective_chat is None or update.effective_chat.type != "private":
        return
    if update.effective_message is None or update.effective_user is None:
        return

    profile_service = context.bot_data.get("profile_service")
    if not isinstance(profile_service, ProfileService):
        return

    language = get_language(update, context)
    if not context.args:
        await update.effective_message.reply_text(translate("setname_usage", language))
        return

    name = " ".join(context.args).strip()
    profile_service.set_display_name(update.effective_user.id, name)
    await update.effective_message.reply_text(translate("setname_updated", language, name=name))


async def remember_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /remember."""

    if update.effective_chat is None or update.effective_chat.type != "private":
        return
    if update.effective_message is None or update.effective_user is None:
        return

    rag_service = context.bot_data.get("rag_service")
    if not isinstance(rag_service, RAGService):
        return

    language = get_language(update, context)
    if not context.args:
        await update.effective_message.reply_text(translate("remember_usage", language))
        return

    text = " ".join(context.args).strip()
    # While an assistant profile is active /remember writes the assistant's own memory (WI-1.3).
    if await remember_for_assistant(update, context, text):
        return
    grant = getattr(context, "contact_grant", None)
    if grant is None and update.effective_user.id not in context.bot_data.get(
        "admin_user_ids", set()
    ):
        return
    with grant.bind() if grant else nullcontext():
        if await rag_service.remember(update.effective_user.id, text) is None:
            return
    await update.effective_message.reply_text(translate("remember_saved", language, text=text))


async def dashboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /dashboard."""

    if update.effective_chat is None or update.effective_chat.type != "private":
        return
    if update.effective_message is None:
        return

    mini_app_url = context.bot_data.get("mini_app_url", "")
    mini_app_dev = context.bot_data.get("mini_app_dev", False)
    api_port = context.bot_data.get("api_port", 8080)
    language = get_language(update, context)
    if not mini_app_url and not mini_app_dev:
        await update.effective_message.reply_text(translate("dashboard_unavailable", language))
        return

    if mini_app_url:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        translate("dashboard_button", language),
                        web_app=WebAppInfo(url=mini_app_url),
                    )
                ]
            ]
        )
        await update.effective_message.reply_text(
            translate("dashboard_button", language),
            reply_markup=keyboard,
        )
        return

    local_url = f"http://127.0.0.1:{api_port}/"
    await update.effective_message.reply_text(
        translate("dashboard_dev_local", language, url=local_url),
    )
