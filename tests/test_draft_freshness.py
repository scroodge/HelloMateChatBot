"""Inbox ordering through Telegram handlers and the owner API, without a live provider."""

import asyncio

import pytest

from app.handlers.business import business_message_handler
from app.handlers.messages import private_text_message
from app.handlers.voice import private_voice_message
from tests.test_config_llm import base_env  # noqa: F401
from tests.test_contact_access import CONTACT, approve, env, update  # noqa: F401

INBOX = "/api/admin/suggestions"
USER_SETTINGS = f"/api/admin/users/{CONTACT}/settings"
GLOBAL_MODE = "/api/admin/settings/business_reply_mode"


@pytest.fixture
def chat(env):  # noqa: F811
    env.data["contact_access"].discover(CONTACT, "Test", "direct")
    approve(env)
    return env


async def receive(chat, text, *, business=False, voice=False, owner=False):
    event = update(business=business, voice=voice, owner=owner, text=text)
    handler = (
        business_message_handler
        if business
        else (private_voice_message if voice else private_text_message)
    )
    await handler(event, chat.ctx)
    event.effective_message.reply_text.assert_not_called()
    chat.ctx.bot.send_message.assert_not_called()


def inbox(chat):
    result = chat.api.get(INBOX)
    assert result.status_code == 200
    return [(s["status"], s["draft_text"]) for s in result.json()]


async def start_generation(chat, *, voice=False, business=False):
    started = asyncio.Event()
    release = asyncio.Event()

    async def draft(user_id, text, **kwargs):
        if text == "New":
            return "New draft"
        started.set()
        await release.wait()
        return "Late draft"

    chat.data["reply_service"].draft_reply.side_effect = draft
    task = asyncio.create_task(receive(chat, "First", business=business, voice=voice))
    await asyncio.wait_for(started.wait(), timeout=3)
    return task, release


@pytest.mark.parametrize("business", [False, True])
@pytest.mark.parametrize("voice", [False, True])
async def test_first_request_finishes_last(chat, business, voice):
    task, release = await start_generation(chat, business=business, voice=voice)
    await receive(chat, "New", business=business)
    before = inbox(chat)
    release.set()
    await task
    assert before == inbox(chat) == [("ready", "New draft")]
    assert chat.data["suggestions_service"].count_pending() == 1


@pytest.mark.parametrize("business", [False, True])
async def test_owner_during_debounce_preserves_history_without_drafting(chat, business):
    chat.data["reply_debounce_service"].delay_seconds = 60
    await receive(chat, "First", business=business)
    await receive(chat, "Second", business=business)
    await receive(chat, "Answered", business=True, owner=True)
    await chat.data["reply_debounce_service"].flush_now(CONTACT)
    assert [(m.authored_by, m.content) for m in chat.db.memory.list_messages(CONTACT)] == [
        ("contact", "First\nSecond"),
        ("owner", "Answered"),
    ]
    chat.data["reply_service"].draft_reply.assert_not_called()
    assert inbox(chat) == []
    assert chat.api.get("/api/admin/owner-reply-pairs").json() == []


@pytest.mark.parametrize("owner_voice", [False, True])
@pytest.mark.parametrize("voice", [False, True])
async def test_owner_while_generating_invalidates_text_and_voice(chat, voice, owner_voice):
    task, release = await start_generation(chat, voice=voice, business=True)
    await receive(chat, "Answered", business=True, owner=True, voice=owner_voice)
    during = inbox(chat)
    release.set()
    await task
    assert during == inbox(chat) == []
    assert chat.data["reply_service"].transcribe_voice.await_count == int(voice)


async def test_owner_after_ready_draft_closes_inbox_without_approving_learning(chat):
    await receive(chat, "First", business=True)
    await receive(chat, "Answered", business=True, owner=True)
    assert inbox(chat) == []
    (pair,) = chat.api.get("/api/admin/owner-reply-pairs").json()
    assert pair["status"] == "pending"
    assert chat.db.feedback.analytics(user_id=None, since=None)["owner_replied"] == 0
    assert chat.api.post(f"/api/admin/owner-reply-pairs/{pair['id']}/confirm").is_success
    assert chat.db.feedback.analytics(user_id=None, since=None)["owner_replied"] == 1


@pytest.mark.parametrize("scope", ["contact", "global"])
@pytest.mark.parametrize("stage", ["queued", "generating", "ready"])
async def test_off_then_suggest_cannot_restore_an_old_draft(chat, scope, stage):
    debounce = chat.data["reply_debounce_service"]
    if stage == "generating":
        task, release = await start_generation(chat)
    else:
        if stage == "queued":
            debounce.delay_seconds = 60
        await receive(chat, "First")
    for mode in ("off", "suggest"):
        if scope == "contact":
            response = chat.api.put(USER_SETTINGS, json={"business_reply_mode": mode})
        else:
            response = chat.api.put(GLOBAL_MODE, params={"value": mode})
        assert response.is_success
    if stage == "generating":
        release.set()
        await task
    await debounce.flush_now(CONTACT)
    assert inbox(chat) == []
    if stage == "queued":
        chat.data["reply_service"].draft_reply.assert_not_called()
    assert chat.db.memory.count_messages(CONTACT) == 1


async def test_late_draft_does_not_replace_newer_queued_status(chat):
    task, release = await start_generation(chat)
    debounce = chat.data["reply_debounce_service"]
    debounce.delay_seconds = 60
    await receive(chat, "New")
    release.set()
    await task
    queued = inbox(chat)
    await debounce.flush_now(CONTACT)
    assert queued == [("queued", None)]
    assert inbox(chat) == [("ready", "New draft")]


@pytest.mark.parametrize("voice", [False, True])
async def test_bot_accepts_owner_update_without_waiting_for_model(chat, voice):
    from unittest.mock import MagicMock

    from telegram.ext import Application

    # Telegram processes updates sequentially. Only the provider work may be outstanding
    # after dispatch. The first message must be recorded before the next update.
    tasks = []
    app = MagicMock(spec=Application)
    app.running = True

    def track(work, **kwargs):
        task = asyncio.create_task(work, **kwargs)
        tasks.append(task)
        return task

    app.create_task.side_effect = track
    chat.ctx.application = app
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        return "Stale"

    chat.data["reply_service"].draft_reply.side_effect = delayed
    try:
        await asyncio.wait_for(receive(chat, "First", business=True, voice=voice), 3)
        await asyncio.wait_for(started.wait(), 3)
        assert chat.db.memory.count_messages(CONTACT) == 1
        await receive(chat, "Answered", business=True, owner=True)
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert inbox(chat) == []
    assert chat.db.memory.count_messages(CONTACT) == 2


async def test_reenabled_debounce_does_not_merge_an_invalidated_turn(chat):
    debounce = chat.data["reply_debounce_service"]
    debounce.delay_seconds = 60
    await receive(chat, "Before")
    settings = chat.data["settings_service"]
    settings.set_business_reply_mode(CONTACT, "off")
    settings.set_business_reply_mode(CONTACT, "suggest")
    await receive(chat, "After")
    await debounce.flush_now(CONTACT)
    assert [m.content for m in chat.db.memory.list_messages(CONTACT)] == ["Before", "After"]
    chat.data["reply_service"].draft_reply.assert_awaited_once_with(
        CONTACT, "After", reply_context=None
    )


async def test_global_off_respects_contact_override_and_other_contacts(chat):
    other = 100000003
    contacts = chat.data["contact_access"]
    contacts.discover(other, "Other", "direct")
    assert chat.api.put(f"/api/admin/users/{other}/approval").is_success
    assert chat.api.put(USER_SETTINGS, json={"business_reply_mode": "suggest"}).is_success
    chat.data["suggestions_service"].record(other, "Other", "Other draft")
    task, release = await start_generation(chat)
    assert chat.api.put(GLOBAL_MODE, params={"value": "off"}).is_success
    release.set()
    await task
    assert inbox(chat) == [("ready", "Late draft")]


async def test_new_voice_closes_text_in_debounce_but_keeps_both_messages(chat):
    chat.data["reply_debounce_service"].delay_seconds = 60
    await receive(chat, "Before")
    await receive(chat, "Next", business=True, voice=True)
    assert [m.content for m in chat.db.memory.list_messages(CONTACT)] == [
        "Before",
        "Test transcription",
    ]
    assert chat.data["reply_service"].draft_reply.await_count == 1
    assert inbox(chat) == [("ready", "Test draft")]
