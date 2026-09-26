"""Free-form task extraction in an active assistant chat (WI-3.3b) with a fake model."""

from __future__ import annotations

import json
from datetime import UTC, datetime, time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.database.db import Database
from app.handlers import messages as messages_handler
from app.handlers.callbacks import callback_router
from app.i18n import translate
from app.services.assistant_service import AssistantService
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_capture import AssistantTaskCapture, TaskCaptureStore
from app.services.assistant_task_extractor import (
    PURPOSE,
    SYSTEM_PROMPT,
    AssistantTaskExtractor,
    parse_model_output,
)
from app.services.assistant_task_service import AssistantTaskService
from app.services.settings_service import SettingsService
from tests.test_assistant_tasks import FakeClock, FakeProfiles
from tests.test_task_handlers import callback_data, make_callback, make_update, reply_of

OWNER = 100000001
STRANGER = 100000009
MINSK = ZoneInfo("Europe/Minsk")


def local(y, mo, d, h, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=MINSK).astimezone(UTC)


NOW = local(2026, 9, 26, 14, 0)  # Saturday 14:00


# -- output validation -------------------------------------------------------------------

MESSAGE = "завтра в 9 утра отвезти Варю на анализы"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            '{"is_task": true, "title": "отвезти Варю на анализы", "when": "завтра в 9 утра"}',
            (True, "отвезти Варю на анализы", "завтра в 9 утра"),
        ),
        (
            '```json\n{"is_task": true, "title": "отвезти Варю", "when": "завтра в 9 утра"}\n```',
            (True, "отвезти Варю", "завтра в 9 утра"),
        ),
        (
            'Вот ответ: {"is_task": true, "title": "отвезти Варю", "when": null} спасибо',
            (True, "отвезти Варю", None),
        ),
        ('{"is_task": false, "title": "", "when": null}', (False, "", None)),
        ('{"is_task": false}', (False, "", None)),
        (
            '{"is_task": true, "title": "отвезти  Варю \\n", "when": "  завтра  в 9 утра "}',
            (True, "отвезти Варю", "завтра в 9 утра"),
        ),
    ],
)
def test_valid_model_output(raw, expected) -> None:
    result = parse_model_output(raw, MESSAGE)
    assert (result.is_task, result.title, result.when) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "не знаю",
        "{not json}",
        "[1, 2]",
        '{"is_task": "yes", "title": "x"}',  # wrong type
        '{"title": "x", "when": null}',  # is_task missing
        '{"is_task": true, "title": "", "when": null}',  # a task without a title
        '{"is_task": true, "title": "' + "x" * 201 + '", "when": null}',
        '{"is_task": true, "title": 5, "when": null}',
        '{"is_task": true, "title": "x", "when": 12}',
    ],
)
def test_malformed_model_output_is_unclear(raw) -> None:
    assert parse_model_output(raw, MESSAGE) is None


def test_a_time_the_model_invented_is_dropped() -> None:
    raw = '{"is_task": true, "title": "отвезти Варю", "when": "1 января 2020 в 3 ночи"}'
    result = parse_model_output(raw, MESSAGE)
    assert result.when is None  # not in the message: never trusted


def test_the_time_copy_is_case_and_space_insensitive() -> None:
    raw = '{"is_task": true, "title": "x", "when": "ЗАВТРА   в 9 утра"}'
    assert parse_model_output(raw, MESSAGE).when == "ЗАВТРА в 9 утра"


def test_the_prompt_forbids_computing_dates() -> None:
    assert "Never invent, convert or compute dates" in SYSTEM_PROMPT and "JSON" in SYSTEM_PROMPT


# -- pre-filter --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "candidate", "strong"),
    [
        ("завтра в 9 утра отвезти Варю на анализы", True, True),
        ("мне нужно купить хлеб", True, False),  # an intent cue, no time
        ("не забыть позвонить маме", True, False),
        ("don't forget the report", True, False),
        ("в конце месяца оплатить счёт", True, True),  # vague times still count as a time mention
        ("расскажи анекдот", False, False),
        ("как дела?", False, False),
        ("что такое рекурсия", False, False),
    ],
)
def test_the_prefilter_keeps_ordinary_chat_away_from_the_model(text, candidate, strong) -> None:
    verdict = AssistantTaskExtractor.classify(text, NOW, MINSK, time(9))
    assert (verdict.is_candidate, verdict.strong) == (candidate, strong)


# -- routing -----------------------------------------------------------------------------


class FakeLLM:
    def __init__(self) -> None:
        self.replies: list = []
        self.calls: list[dict] = []

    async def complete(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def task_json(title, when=None, is_task=True) -> str:
    return json.dumps({"is_task": is_task, "title": title, "when": when}, ensure_ascii=False)


@pytest.fixture()
def env(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'extract.db'}") as db:
        settings_service = SettingsService(db.settings, "ru", 9)
        settings = AssistantSettings(settings_service)
        clock = FakeClock(NOW)
        tasks = AssistantTaskService(
            repository=db.assistant_tasks,
            settings=settings,
            profile_service=FakeProfiles(),
            clock=clock,
        )
        capture = AssistantTaskCapture(
            store=TaskCaptureStore(clock), tasks=tasks, settings=settings
        )
        llm = FakeLLM()
        assistant = MagicMock(spec=AssistantService)
        assistant.is_active.return_value = True
        assistant.reply = AsyncMock(return_value="ответ ассистента")
        context = MagicMock()
        context.bot_data = {
            "settings_service": settings_service,
            "admin_user_ids": {OWNER},
            "assistant_task_service": tasks,
            "assistant_task_capture": capture,
            "assistant_task_extractor": AssistantTaskExtractor(llm),
            "assistant_service": assistant,
        }
        yield context, tasks, capture, llm, assistant


def sent_texts(update) -> list[str]:
    return [call.args[0] for call in update.effective_message.reply_text.await_args_list]


async def route(context, update):
    with patch.object(messages_handler, "handle_incoming_text", new=AsyncMock()) as pipeline:
        await messages_handler.private_text_message(update, context)
    return pipeline


@pytest.mark.asyncio
async def test_a_free_form_task_becomes_a_confirmed_draft_not_an_assistant_reply(env) -> None:
    context, tasks, _, llm, assistant = env
    llm.replies = [task_json("отвезти Варю на анализы", "завтра в 9 утра")]
    update = make_update(OWNER, "завтра в 9 утра отвезти Варю на анализы")
    pipeline = await route(context, update)

    pipeline.assert_not_awaited()
    assistant.reply.assert_not_awaited()
    text, markup = reply_of(update)
    assert "отвезти Варю на анализы" in text and "воскресенье, 27 сентября, 09:00" in text
    assert [d.split(":")[1] for d in callback_data(markup)] == ["ok", "edit", "no"]
    assert tasks.list_tasks(OWNER) == []  # nothing is stored before confirmation

    ok = next(d for d in callback_data(markup) if d.startswith("task:ok:"))
    await callback_router(make_callback(OWNER, ok), context)
    (task,) = tasks.list_tasks(OWNER)
    assert (task.title, task.source, task.due_at) == (
        "отвезти Варю на анализы",
        "chat",
        local(2026, 9, 27, 9, 0),
    )


@pytest.mark.asyncio
async def test_the_model_call_is_traced_as_assistant_task_parse_with_the_message(env) -> None:
    context, _, _, llm, _ = env
    llm.replies = [task_json("позвонить маме", "завтра в 18:00")]
    await route(context, make_update(OWNER, "завтра в 18:00 позвонить маме"))
    (call,) = llm.calls
    assert call["purpose"] == PURPOSE == "assistant_task_parse"
    assert call["contact_user_id"] == OWNER
    assert call["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert call["messages"][1] == {"role": "user", "content": "завтра в 18:00 позвонить маме"}


@pytest.mark.asyncio
async def test_a_free_form_series_is_understood_too(env) -> None:
    context, _, _, llm, _ = env
    llm.replies = [task_json("зарядка", "каждый день в 7")]
    update = make_update(OWNER, "каждый день в 7 зарядка")
    await route(context, update)
    assert "🔁 Повторяется: каждый день" in reply_of(update)[0]


@pytest.mark.asyncio
async def test_the_grammar_not_the_model_decides_the_time(env) -> None:
    context, _, _, llm, _ = env
    # The model tries to smuggle in a date that is not in the message: it is dropped.
    llm.replies = [task_json("отвезти Варю", "1 января 2020 в 3 ночи")]
    update = make_update(OWNER, "завтра в 9 отвезти Варю на анализы")
    await route(context, update)
    text = reply_of(update)[0]
    assert "2020" not in text and "Когда напомнить" in text  # asks for the time instead


@pytest.mark.asyncio
async def test_a_task_without_a_time_asks_when(env) -> None:
    context, _, capture, llm, _ = env
    llm.replies = [task_json("купить хлеб")]
    update = make_update(OWNER, "мне нужно купить хлеб")
    await route(context, update)
    assert "Когда напомнить" in reply_of(update)[0] and capture.has_pending(OWNER)


@pytest.mark.asyncio
async def test_a_message_the_model_calls_conversation_gets_a_normal_assistant_reply(env) -> None:
    context, tasks, _, llm, assistant = env
    llm.replies = [task_json("", None, is_task=False)]
    update = make_update(OWNER, "завтра в 9 у меня экзамен, помоги подготовиться")
    await route(context, update)
    assert len(llm.calls) == 1
    assistant.reply.assert_awaited_once()  # routing continued exactly as before
    assert tasks.list_tasks(OWNER) == []


@pytest.mark.asyncio
async def test_ordinary_chat_never_calls_the_model(env) -> None:
    context, _, _, llm, assistant = env
    await route(context, make_update(OWNER, "расскажи анекдот про программистов"))
    assert llm.calls == []
    assistant.reply.assert_awaited_once()


@pytest.mark.asyncio
async def test_malformed_output_with_a_clear_time_hints_and_still_answers(env) -> None:
    context, tasks, _, llm, assistant = env
    llm.replies = ["это не JSON"]
    update = make_update(OWNER, "завтра в 9 отвезти Варю на анализы")
    await route(context, update)
    assert sent_texts(update) == [
        translate("task_extract_unclear", "ru"),  # a clarifying hint first
        "ответ ассистента",  # then the normal assistant reply, as before
    ]
    assistant.reply.assert_awaited_once()
    assert tasks.list_tasks(OWNER) == []


@pytest.mark.asyncio
async def test_malformed_output_without_a_time_is_silent(env) -> None:
    context, _, _, llm, assistant = env
    llm.replies = ["???"]
    update = make_update(OWNER, "мне нужно купить хлеб")
    await route(context, update)
    assert sent_texts(update) == ["ответ ассистента"]  # no hint, just the normal reply
    assistant.reply.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_model_failure_never_breaks_the_chat(env) -> None:
    context, _, _, llm, assistant = env
    llm.replies = [RuntimeError("model is down")]
    update = make_update(OWNER, "завтра в 9 отвезти Варю")
    await route(context, update)
    assert sent_texts(update) == ["ответ ассистента"]
    assistant.reply.assert_awaited_once()


@pytest.mark.asyncio
async def test_extraction_only_runs_in_an_active_assistant_chat(env) -> None:
    context, _, _, llm, assistant = env
    assistant.is_active.return_value = False  # no profile switched on
    llm.replies = [task_json("x", "завтра в 9")]
    update = make_update(OWNER, "завтра в 9 отвезти Варю")
    pipeline = await route(context, update)
    assert llm.calls == [] and pipeline.await_count == 1  # today's contact routing, unchanged


@pytest.mark.asyncio
async def test_the_setting_turns_extraction_off(env) -> None:
    context, _, capture, llm, assistant = env
    capture.settings.set("assistant_task_extraction_enabled", OWNER, "0")
    update = make_update(OWNER, "завтра в 9 отвезти Варю")
    await route(context, update)
    assert llm.calls == []
    assistant.reply.assert_awaited_once()


@pytest.mark.asyncio
async def test_strangers_and_business_messages_never_reach_the_model(env) -> None:
    context, _, _, llm, _ = env
    llm.replies = [task_json("x", "завтра в 9")]
    stranger = make_update(STRANGER, "завтра в 9 отвезти Варю")
    assert (await route(context, stranger)).await_count == 1
    business = make_update(OWNER, "завтра в 9 отвезти Варю")
    business.effective_message.business_connection_id = "connection"
    await route(context, business)
    assert llm.calls == []


@pytest.mark.asyncio
async def test_trigger_phrases_and_list_questions_keep_their_deterministic_paths(env) -> None:
    context, _, _, llm, _ = env
    await route(context, make_update(OWNER, "напомни завтра в 9 отвезти Варю"))
    await route(context, make_update(OWNER, "какие у меня задачи?"))
    assert llm.calls == []  # no model call for either


@pytest.mark.asyncio
async def test_a_pending_answer_is_consumed_before_extraction(env) -> None:
    context, _, capture, llm, _ = env
    capture.start(OWNER, "купить хлеб", "chat")  # now waiting for "when?"
    update = make_update(OWNER, "завтра в 9")
    await route(context, update)
    assert llm.calls == []
    assert "купить хлеб" in reply_of(update)[0]


@pytest.mark.asyncio
async def test_a_draft_from_extraction_can_be_cancelled(env) -> None:
    context, tasks, capture, llm, _ = env
    llm.replies = [task_json("отвезти Варю", "завтра в 9")]
    update = make_update(OWNER, "завтра в 9 отвезти Варю")
    await route(context, update)
    no = next(d for d in callback_data(reply_of(update)[1]) if d.startswith("task:no:"))
    await callback_router(make_callback(OWNER, no), context)
    assert tasks.list_tasks(OWNER) == [] and not capture.has_pending(OWNER)
