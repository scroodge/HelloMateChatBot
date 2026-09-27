"""``/repair reembed`` (WI-2.2): the cheap, idempotent trigger for the re-embed sweep."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.config import Config
from app.database.db import Database
from app.handlers import status as status_handlers
from app.main import build_application
from app.services.assistant_diagnostics import AssistantDiagnostics
from app.services.assistant_reembed_service import AssistantReembedService
from tests.test_config_llm import base_env  # noqa: F401  (fixture)
from tests.test_task_handlers import make_update, reply_of

OWNER = 100000001


def make_diagnostics(embedding_model: str = "bge-m3"):
    diagnostics = MagicMock(spec=AssistantDiagnostics)
    diagnostics.embedding_model = embedding_model
    return diagnostics


def make_context(*, diagnostics=None, reembed=None, admin=True):
    context = MagicMock()
    context.bot_data = {"admin_user_ids": {OWNER} if admin else set()}
    if diagnostics is not None:
        context.bot_data["assistant_diagnostics"] = diagnostics
    if reembed is not None:
        context.bot_data["assistant_reembed_service"] = reembed
    return context


async def run(context, text: str) -> str:
    update = make_update(OWNER, text)
    context.args = text.split()[1:]  # CommandHandler normally fills this in; the mock does not
    await status_handlers.repair_command(update, context)
    return reply_of(update)[0]


@pytest.mark.asyncio
async def test_repair_reembed_starts_the_sweep_with_the_configured_model() -> None:
    diagnostics = make_diagnostics()
    reembed = MagicMock(spec=AssistantReembedService)
    reembed.start.return_value = ["k1", "k2", "k3"]
    context = make_context(diagnostics=diagnostics, reembed=reembed)

    text = await run(context, "/repair reembed")

    reembed.start.assert_called_once_with("bge-m3")
    assert "bge-m3" in text


@pytest.mark.asyncio
async def test_repair_reembed_is_case_insensitive() -> None:
    diagnostics = make_diagnostics()
    reembed = MagicMock(spec=AssistantReembedService)
    context = make_context(diagnostics=diagnostics, reembed=reembed)
    await run(context, "/repair REEMBED")
    reembed.start.assert_called_once()


@pytest.mark.asyncio
async def test_repair_reembed_without_the_reembed_service_says_so() -> None:
    context = make_context(diagnostics=make_diagnostics(), reembed=None)
    assert "не сконфигур" in (await run(context, "/repair reembed")).lower()


@pytest.mark.asyncio
async def test_repair_reembed_without_diagnostics_says_so() -> None:
    reembed = MagicMock(spec=AssistantReembedService)
    context = make_context(diagnostics=None, reembed=reembed)
    assert "не сконфигур" in (await run(context, "/repair reembed")).lower()
    reembed.start.assert_not_called()


@pytest.mark.asyncio
async def test_a_failing_start_is_reported_not_crashed() -> None:
    diagnostics = make_diagnostics()
    reembed = MagicMock(spec=AssistantReembedService)
    reembed.start.side_effect = RuntimeError("db locked")
    context = make_context(diagnostics=diagnostics, reembed=reembed)
    text = await run(context, "/repair reembed")
    assert "Не удалось" in text


@pytest.mark.asyncio
async def test_a_stranger_cannot_trigger_reembed() -> None:
    diagnostics = make_diagnostics()
    reembed = MagicMock(spec=AssistantReembedService)
    context = make_context(diagnostics=diagnostics, reembed=reembed, admin=False)
    await run(context, "/repair reembed")
    reembed.start.assert_not_called()


@pytest.mark.asyncio
async def test_plain_repair_without_arguments_is_unaffected() -> None:
    diagnostics = make_diagnostics()
    diagnostics.repair.return_value = []
    reembed = MagicMock(spec=AssistantReembedService)
    context = make_context(diagnostics=diagnostics, reembed=reembed)
    await run(context, "/repair")
    diagnostics.repair.assert_called_once_with(OWNER)
    reembed.start.assert_not_called()


# -- wiring ------------------------------------------------------------------------------


def test_the_running_application_wires_the_reembed_service(base_env) -> None:  # noqa: F811
    base_env.setenv("ADMIN_USER_IDS", "100000001")
    config = Config.from_env()
    with Database(config.database_url) as db:
        application = build_application(config, db)
    reembed = application.bot_data["assistant_reembed_service"]
    assert isinstance(reembed, AssistantReembedService)
