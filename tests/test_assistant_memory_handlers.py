"""Assistant memory in the chat (WI-1.3): the filter, auto-capture, /memory, "запомни", [Забыть]."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import Config
from app.database.db import Database
from app.handlers import memory as memory_handlers
from app.handlers import messages as messages_handler
from app.handlers.callbacks import callback_router
from app.handlers.commands import remember_command
from app.main import build_application
from app.services.assistant_context import AssistantContextCompiler
from app.services.assistant_memory_filter import (
    SYSTEM_PROMPT,
    AssistantMemoryCapture,
    AssistantMemoryFilter,
)
from app.services.assistant_memory_service import AssistantMemoryService
from app.services.assistant_service import AssistantService
from app.services.assistant_settings import AssistantSettings
from app.services.assistant_task_service import AssistantTaskService
from app.services.memory_service import MemoryService
from app.services.rag_service import RAGService
from app.services.settings_service import SettingsService
from tests.test_assistant_memory import FakeEmbedder
from tests.test_assistant_tasks import FakeClock, FakeProfiles
from tests.test_config_llm import base_env  # noqa: F401  (fixture)
from tests.test_task_handlers import callback_data, local, make_callback, make_update, reply_of

OWNER = 100000001
SECOND_ADMIN = 100000002
STRANGER = 100000009
PERSONA = "Ты учитель английского."
FACT_JSON = (
    '{"store": true, "content": "Дочь владельца зовут Варя", '
    '"category": "person", "permanence": "permanent"}'
)
LOCALES = Path(__file__).resolve().parent.parent / "app" / "i18n" / "locales"


class Env:
    """Everything the handlers need, wired like ``build_application`` does it."""

    def __init__(self, db: Database) -> None:
        self.db = db
        settings_service = SettingsService(
            db.settings, default_language="ru", default_greeting_hour=9
        )
        self.settings = AssistantSettings(settings_service)
        self.clock = FakeClock(local(2026, 9, 26, 14, 0))
        self.embedder = FakeEmbedder(
            {
                "Дочь владельца зовут Варя": (1, 0, 0),
                "моя дочь Варя": (1, 0, 0),
                "как зовут мою дочь": (0.9, 0.1, 0),
                "Мою дочь зовут Варя": (0.95, 0.05, 0),
                "я не ем мясо": (0, 1, 0),
            }
        )
        self.memory = AssistantMemoryService(
            repository=db.assistant_memories,
            embedding_service=self.embedder,
            settings=self.settings,
            clock=self.clock,
        )
        self.reply_llm = MagicMock()
        self.reply_llm.complete = AsyncMock(return_value="Конечно, помогу.")
        self.filter_llm = MagicMock()
        self.filter_llm.complete = AsyncMock(return_value=FACT_JSON)
        self.capture = AssistantMemoryCapture(
            memory=self.memory,
            memory_filter=AssistantMemoryFilter(self.filter_llm),
            settings=self.settings,
        )
        self.assistant = AssistantService(
            repository=db.assistant_profiles,
            memory_service=MemoryService(db.memory, window_size=20),
            llm_service=self.reply_llm,
            settings_service=settings_service,
            enabled=True,
        )
        tasks = AssistantTaskService(
            repository=db.assistant_tasks,
            settings=self.settings,
            profile_service=FakeProfiles(),
            clock=self.clock,
        )
        self.assistant.attach_context(AssistantContextCompiler(), tasks, self.clock)
        self.assistant.attach_memory(self.memory)
        profile = self.assistant.create_or_update(OWNER, "english", PERSONA)
        self.assistant.set_active(OWNER, profile.id)
        self.background: list[asyncio.Task] = []
        self.context = MagicMock()
        self.context.args = []
        self.context.bot.send_message = AsyncMock()
        self.context.application.create_task = self._spawn
        self.context.bot_data = {
            "settings_service": settings_service,
            "admin_user_ids": {OWNER, SECOND_ADMIN},
            "assistant_service": self.assistant,
            "assistant_memory_capture": self.capture,
        }

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self.background.append(task)
        return task

    async def settle(self) -> None:
        await asyncio.gather(*self.background)

    def stored(self, owner_id: int = OWNER):
        return self.db.assistant_memories.list_active(owner_id)


@pytest.fixture()
def env(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'memory_chat.db'}") as db:
        yield Env(db)


# -- the evaluator -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rule_skips_never_reach_the_model(env) -> None:
    for text in ("привет как дела", "мой пароль hunter2", "напомни завтра позвонить", "как дела?"):
        verdict = await env.capture.filter.evaluate(OWNER, text)
        assert verdict.store is False
    env.filter_llm.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_model_sees_the_purpose_the_policy_and_only_the_owners_words(env) -> None:
    verdict = await env.capture.filter.evaluate(OWNER, "Мою  дочь зовут Варя")
    assert verdict.store and verdict.content == "Дочь владельца зовут Варя"
    call = env.filter_llm.complete.await_args
    assert call.kwargs["purpose"] == "assistant_memory_filter"
    assert call.args[0][0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert call.args[0][1] == {"role": "user", "content": "Мою дочь зовут Варя"}
    assert "Do NOT store" in SYSTEM_PROMPT and "tasks or reminders" in SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_an_unreachable_model_is_a_skip_not_an_error(env) -> None:
    env.filter_llm.complete.side_effect = RuntimeError("model down")
    verdict = await env.capture.filter.evaluate(OWNER, "Мою дочь зовут Варя")
    assert (verdict.store, verdict.reason) == (False, "model_error")


# -- automatic capture ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_capture_stores_an_auto_captured_fact_for_the_owner(env) -> None:
    result = await env.capture.auto_capture(OWNER, "Мою дочь зовут Варя")
    memory = result.memory
    assert (memory.source, memory.permanence, memory.category) == (
        "auto_captured",
        "permanent",
        "person",
    )
    assert memory.owner_id == OWNER and memory.profile_id is None


@pytest.mark.asyncio
async def test_auto_capture_off_never_calls_the_model(env) -> None:
    env.capture.set_capture(OWNER, False)
    assert await env.capture.auto_capture(OWNER, "Мою дочь зовут Варя") is None
    env.filter_llm.complete.assert_not_awaited()
    assert env.stored() == []


@pytest.mark.asyncio
async def test_capture_is_on_by_default_as_the_owner_decided(env) -> None:
    assert env.capture.capture_enabled(OWNER) and env.capture.notify_enabled(OWNER)


@pytest.mark.asyncio
async def test_a_model_that_wants_to_store_a_password_is_stopped(env) -> None:
    env.filter_llm.complete.return_value = (
        '{"store": true, "content": "Пароль от сервера hunter2", "category": "fact"}'
    )
    message = "Вход на сервер только по ключу, логин admin"
    assert await env.capture.auto_capture(OWNER, message) is None
    assert env.stored() == []


@pytest.mark.asyncio
async def test_a_repeated_fact_is_not_announced_again(env) -> None:
    assert await env.capture.auto_capture(OWNER, "Мою дочь зовут Варя") is not None
    assert await env.capture.auto_capture(OWNER, "Мою дочь зовут Варя") is None
    assert len(env.stored()) == 1


@pytest.mark.asyncio
async def test_a_crash_inside_capture_never_escapes(env) -> None:
    env.memory.remember = AsyncMock(side_effect=RuntimeError("db locked"))
    assert await env.capture.auto_capture(OWNER, "Мою дочь зовут Варя") is None


# -- the chat: reply first, then a visible note --------------------------------------------


@pytest.mark.asyncio
async def test_the_reply_goes_out_and_then_the_owner_sees_a_note_with_a_forget_button(env) -> None:
    update = make_update(OWNER, "Мою дочь зовут Варя")
    await messages_handler.private_text_message(update, env.context)
    assert update.effective_message.reply_text.await_args.args[0] == "Конечно, помогу."
    env.context.bot.send_message.assert_not_awaited()  # capture runs in the background

    await env.settle()
    call = env.context.bot.send_message.await_args
    assert call.args[1] == "🧠 Запомнил: Дочь владельца зовут Варя"
    (data,) = callback_data(call.kwargs["reply_markup"])
    (memory,) = env.stored()
    assert data == f"mem:forget:{memory.id}" and len(data.encode()) < 64


@pytest.mark.asyncio
async def test_with_notifications_off_the_fact_is_stored_silently(env) -> None:
    env.settings.set("assistant_memory_notify", OWNER, "0")
    update = make_update(OWNER, "Мою дочь зовут Варя")
    await messages_handler.private_text_message(update, env.context)
    await env.settle()
    assert len(env.stored()) == 1
    env.context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failing_memory_model_never_blocks_the_reply(env) -> None:
    env.filter_llm.complete.side_effect = RuntimeError("model down")
    update = make_update(OWNER, "Мою дочь зовут Варя")
    await messages_handler.private_text_message(update, env.context)
    await env.settle()
    assert update.effective_message.reply_text.await_args.args[0] == "Конечно, помогу."
    assert env.stored() == []
    env.context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_reminder_is_a_task_not_a_memory(env) -> None:
    update = make_update(OWNER, "напомни завтра в 9 позвонить маме")
    await messages_handler.private_text_message(update, env.context)
    await env.settle()
    env.filter_llm.complete.assert_not_awaited()
    assert env.stored() == []


# -- explicit "запомни ..." ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_explicit_remember_is_permanent_user_confirmed_and_uses_no_model(env) -> None:
    update = make_update(OWNER, "Запомни, что моя дочь Варя")
    await messages_handler.private_text_message(update, env.context)
    text, markup = reply_of(update)
    (memory,) = env.stored()
    assert text == "🧠 Запомнил: моя дочь Варя"
    assert (memory.source, memory.permanence) == ("user_confirmed", "permanent")
    assert callback_data(markup) == [f"mem:forget:{memory.id}"]
    env.reply_llm.complete.assert_not_awaited()
    env.filter_llm.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_explicit_remember_of_a_known_fact_promotes_it(env) -> None:
    await env.capture.auto_capture(OWNER, "Мою дочь зовут Варя")
    update = make_update(OWNER, "запомни: моя дочь Варя")
    await messages_handler.private_text_message(update, env.context)
    assert "Теперь это постоянная память" in reply_of(update)[0]
    (memory,) = env.stored()
    assert memory.source == "user_confirmed"


@pytest.mark.asyncio
async def test_an_explicit_remember_of_a_secret_is_refused(env) -> None:
    update = make_update(OWNER, "запомни мой пароль hunter2")
    assert await memory_handlers.handle_explicit_remember(update, env.context) is True
    assert "не запоминаю" in reply_of(update)[0]
    assert env.stored() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["remember to call mom", "запомни напомни завтра", "привет"])
async def test_tasks_and_chat_are_not_taken_as_explicit_memories(env, text) -> None:
    update = make_update(OWNER, text)
    assert await memory_handlers.handle_explicit_remember(update, env.context) is False
    assert env.stored() == []


@pytest.mark.asyncio
async def test_without_an_active_assistant_remember_is_left_alone(env) -> None:
    env.assistant.set_active(OWNER, None)
    update = make_update(OWNER, "запомни что моя дочь Варя")
    assert await memory_handlers.handle_explicit_remember(update, env.context) is False
    assert env.stored() == []


@pytest.mark.asyncio
async def test_the_remember_command_writes_assistant_memory_only_in_an_assistant_chat(env) -> None:
    rag = MagicMock(spec=RAGService)
    rag.remember = AsyncMock()
    env.context.bot_data["rag_service"] = rag
    env.context.args = ["я", "не", "ем", "мясо"]

    update = make_update(OWNER, "/remember я не ем мясо")
    await remember_command(update, env.context)
    assert [m.content for m in env.stored()] == ["я не ем мясо"]
    rag.remember.assert_not_awaited()

    env.assistant.set_active(OWNER, None)  # outside an assistant chat: unchanged behaviour
    update = make_update(OWNER, "/remember я не ем мясо")
    await remember_command(update, env.context)
    rag.remember.assert_awaited_once_with(OWNER, "я не ем мясо")
    assert len(env.stored()) == 1


# -- /memory and the forget button ---------------------------------------------------------


@pytest.mark.asyncio
async def test_memory_lists_what_is_remembered_with_ids_and_the_capture_state(env) -> None:
    await env.capture.remember_explicit(OWNER, "моя дочь Варя")
    await env.capture.memory.remember(OWNER, "я не ем мясо", source="auto_captured")
    update = make_update(OWNER, "/memory")
    await memory_handlers.memory_command(update, env.context)
    text = reply_of(update)[0]
    assert "Что я помню (2)" in text and "Автозапоминание: включено" in text
    assert "📌 моя дочь Варя" in text and "• я не ем мясо" in text
    assert "/memory forget" in text


@pytest.mark.asyncio
async def test_memory_on_an_empty_store_says_so(env) -> None:
    update = make_update(OWNER, "/memory")
    await memory_handlers.memory_command(update, env.context)
    assert "Пока ничего не помню" in reply_of(update)[0]


@pytest.mark.asyncio
async def test_memory_forget_removes_the_row_and_only_your_own(env) -> None:
    await env.capture.remember_explicit(OWNER, "моя дочь Варя")
    (memory,) = env.stored()
    env.context.args = ["forget", str(memory.id)]

    other = make_update(SECOND_ADMIN, f"/memory forget {memory.id}")
    await memory_handlers.memory_command(other, env.context)
    assert "уже нет" in reply_of(other)[0] and len(env.stored()) == 1

    mine = make_update(OWNER, f"/memory forget {memory.id}")
    await memory_handlers.memory_command(mine, env.context)
    assert "Забыл: моя дочь Варя" in reply_of(mine)[0] and env.stored() == []


@pytest.mark.asyncio
async def test_memory_on_and_off_switch_auto_capture(env) -> None:
    env.context.args = ["off"]
    await memory_handlers.memory_command(make_update(OWNER, "/memory off"), env.context)
    assert env.capture.capture_enabled(OWNER) is False
    env.context.args = ["on"]
    await memory_handlers.memory_command(make_update(OWNER, "/memory on"), env.context)
    assert env.capture.capture_enabled(OWNER) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [["forget"], ["forget", "abc"], ["wipe"], ["on", "now"]])
async def test_memory_with_wrong_arguments_shows_usage(env, args) -> None:
    env.context.args = args
    update = make_update(OWNER, "/memory " + " ".join(args))
    await memory_handlers.memory_command(update, env.context)
    assert "Использование: /memory" in reply_of(update)[0]


@pytest.mark.asyncio
async def test_memory_is_owner_only(env) -> None:
    await env.capture.remember_explicit(OWNER, "моя дочь Варя")
    update = make_update(STRANGER, "/memory")
    await memory_handlers.memory_command(update, env.context)
    replies = update.effective_message.reply_text.await_args_list
    assert all("моя дочь Варя" not in call.args[0] for call in replies)


@pytest.mark.asyncio
async def test_the_forget_button_deletes_the_memory_and_edits_the_note(env) -> None:
    await env.capture.remember_explicit(OWNER, "моя дочь Варя")
    (memory,) = env.stored()
    press = make_callback(OWNER, f"mem:forget:{memory.id}")
    await callback_router(press, env.context)
    press.callback_query.edit_message_text.assert_awaited_once_with("🧠 Забыл: моя дочь Варя")
    assert env.stored() == []

    again = make_callback(OWNER, f"mem:forget:{memory.id}")
    await callback_router(again, env.context)  # a second tap must not blow up
    assert again.callback_query.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("presser", [STRANGER, SECOND_ADMIN])
async def test_only_the_owner_of_a_memory_can_forget_it(env, presser) -> None:
    await env.capture.remember_explicit(OWNER, "моя дочь Варя")
    (memory,) = env.stored()
    press = make_callback(presser, f"mem:forget:{memory.id}")
    await callback_router(press, env.context)
    assert len(env.stored()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["mem:forget", "mem:forget:x", "mem:wipe:1", "mem:forget:1:2"])
async def test_malformed_memory_callbacks_are_ignored(env, data) -> None:
    await env.capture.remember_explicit(OWNER, "моя дочь Варя")
    await callback_router(make_callback(OWNER, data), env.context)
    assert len(env.stored()) == 1


# -- memory in the reply -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_remembered_fact_reaches_the_prompt_when_relevant(env) -> None:
    await env.capture.remember_explicit(OWNER, "моя дочь Варя")
    await env.assistant.reply(OWNER, "как зовут мою дочь")
    messages = env.reply_llm.complete.await_args.args[0]
    assert messages[0] == {"role": "system", "content": PERSONA}
    assert "What you know about the owner:\n- моя дочь Варя" in messages[1]["content"]


@pytest.mark.asyncio
async def test_a_short_message_still_gets_the_permanent_facts(env) -> None:
    await env.capture.remember_explicit(OWNER, "моя дочь Варя")
    await env.capture.memory.remember(OWNER, "я не ем мясо", source="auto_captured")
    await env.assistant.reply(OWNER, "привет")
    context_text = env.reply_llm.complete.await_args.args[0][1]["content"]
    assert "моя дочь Варя" in context_text and "я не ем мясо" not in context_text


@pytest.mark.asyncio
async def test_a_conflicted_fact_is_marked_as_possibly_outdated_in_the_prompt(env) -> None:
    env.embedder.vectors.update(
        {
            "Живёт в Минске": (0.8, 0.6, 0),
            "Живёт в Гродно": (0.8, -0.6, 0),
            "где я живу": (1, 0, 0),
        }
    )
    memory = env.capture.memory
    await memory.remember(
        OWNER, "Живёт в Минске", source="user_confirmed", permanence="permanent", category="fact"
    )
    await memory.remember(OWNER, "Живёт в Гродно", source="auto_captured", category="fact")
    await env.assistant.reply(OWNER, "где я живу")
    context_text = env.reply_llm.complete.await_args.args[0][1]["content"]
    assert "- Живёт в Гродно (may be outdated)" in context_text
    assert "- Живёт в Минске\n" in context_text + "\n"


@pytest.mark.asyncio
async def test_memory_failures_never_break_the_chat(env) -> None:
    env.assistant.memory = MagicMock()
    env.assistant.memory.recall = AsyncMock(side_effect=RuntimeError("db locked"))
    assert await env.assistant.reply(OWNER, "как зовут мою дочь") == "Конечно, помогу."


@pytest.mark.asyncio
async def test_another_owners_memory_never_reaches_this_owners_prompt(env) -> None:
    await env.capture.memory.remember(
        SECOND_ADMIN, "моя дочь Варя", source="user_confirmed", permanence="permanent"
    )
    await env.assistant.reply(OWNER, "как зовут мою дочь")
    assert "Варя" not in env.reply_llm.complete.await_args.args[0][1]["content"]


# -- the words and the wiring --------------------------------------------------------------


def test_every_memory_string_exists_in_both_languages_with_the_same_placeholders() -> None:
    ru = json.loads((LOCALES / "ru.json").read_text(encoding="utf-8"))
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    keys = {key for key in ru if key.startswith("memory_")}
    assert keys and keys == {key for key in en if key.startswith("memory_")}
    for key in keys:
        assert set(re.findall(r"{(\w+)}", ru[key])) == set(re.findall(r"{(\w+)}", en[key])), key


def test_the_running_application_captures_memory_for_the_assistant(base_env) -> None:  # noqa: F811
    base_env.setenv("ADMIN_USER_IDS", "100000001")
    config = Config.from_env()
    with Database(config.database_url) as db:
        application = build_application(config, db)
    capture = application.bot_data["assistant_memory_capture"]
    assert isinstance(capture, AssistantMemoryCapture)
    assert application.bot_data["assistant_service"].memory is capture.memory


@pytest.mark.asyncio
async def test_an_explicit_remember_never_duplicates_a_fact_stored_under_a_category(env) -> None:
    await env.capture.auto_capture(OWNER, "Мою дочь зовут Варя")  # category "person"
    result = await env.capture.remember_explicit(OWNER, "моя дочь Варя")  # no category
    assert result.status == "promoted"
    assert len(env.stored()) == 1
