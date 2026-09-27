"""Callback query handlers."""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from app.handlers.memory import memory_callback
from app.handlers.mood import mood_callback
from app.handlers.tasks import task_callback


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route callback queries to feature handlers."""

    if update.callback_query is None:
        return

    data = update.callback_query.data or ""
    if data.startswith("mood:"):
        await mood_callback(update, context)
    elif data.startswith("mem:"):
        await memory_callback(update, context)
    elif data.startswith("task:"):
        await task_callback(update, context)
