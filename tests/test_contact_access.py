"""Owner admission across the assembled API, Telegram handlers and background work."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from telegram.ext import ApplicationHandlerStop

from app.api.main import create_api_app
from app.config import Config
from app.database.db import Database
from app.handlers.business import business_message_handler
from app.handlers.commands import guard_contact_command, remember_command, start
from app.handlers.messages import private_text_message
from app.handlers.mood import mood_callback
from app.handlers.voice import private_voice_message
from app.main import build_application
from app.services.processing_status_service import ProcessingStatusService
from app.services.shadow_review_service import ShadowReviewService
from tests.test_api_auth import _build_init_data
from tests.test_config_llm import base_env  # noqa: F401

OWNER = 100000001
CONTACT = 100000002
APPROVAL = f"/api/admin/users/{CONTACT}/approval"
HISTORY = f"/api/admin/users/{CONTACT}/messages"
DISCOVERED = "/api/admin/discovered-chats"


@pytest.fixture
def env(base_env, tmp_path):  # noqa: F811
    base_env.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'access.db'}")
    base_env.setenv("ADMIN_USER_IDS", str(OWNER))
    base_env.setenv("MINI_APP_DEV", "false")
    base_env.setenv("REPLY_DEBOUNCE_SECONDS", "0")
    base_env.setenv("AI_REPLIES_ENABLED", "false")
    config = Config.from_env()
    with Database(config.database_url) as db:
        status = ProcessingStatusService()
        data = build_application(config, db, status).bot_data
        data["business_service"].save_connection(
            connection_id="test", owner_user_id=OWNER, is_enabled=True
        )
        data["reply_service"].draft_reply = AsyncMock(return_value="Test draft")
        data["reply_service"].transcribe_voice = AsyncMock(return_value="Test transcription")
        ctx = SimpleNamespace(bot_data=data, bot=SimpleNamespace(send_message=AsyncMock()))
        client = TestClient(create_api_app(config, db, status))
        client.headers["X-Telegram-Init-Data"] = _build_init_data(config.bot_token, OWNER)
        yield SimpleNamespace(
            db=db, ctx=ctx, data=data, api=client, status=status, token=config.bot_token
        )
        client.close()


def update(*, business=False, voice=False, owner=False, text="Synthetic contact text"):
    m = MagicMock()
    m.chat.id = CONTACT
    m.chat.type = "private"
    m.chat.full_name = "Test contact"
    m.from_user.id = OWNER if owner else CONTACT
    m.from_user.full_name = "Owner" if owner else m.chat.full_name
    m.business_connection_id = "test" if business else None
    m.sender_business_bot = m.reply_to_message = m.quote = None
    m.text = None if voice else text
    m.reply_text = AsyncMock()
    if voice:
        m.voice.get_file = AsyncMock()
        m.voice.get_file.return_value.download_as_bytearray = AsyncMock(return_value=b"synthetic")
    else:
        m.voice = None
    return SimpleNamespace(
        effective_chat=m.chat,
        effective_user=m.from_user,
        effective_message=m,
        business_message=m if business else None,
        edited_business_message=None,
    )


def approve(env):
    assert env.api.put(APPROVAL).json() == {"approved": True}


def revoke(env):
    assert env.api.delete(APPROVAL).json() == {"approved": False}


@pytest.mark.parametrize("business", [False, True])
async def test_revocation_during_transcription_discards_audio_result(env, business):
    handler = business_message_handler if business else private_voice_message
    event = update(business=business, voice=True)
    await handler(event, env.ctx)
    approve(env)

    async def transcribe(provider, audio):
        revoke(env)
        approve(env)
        return "Old transcription"

    replies = env.data["reply_service"]
    replies.transcribe_voice.side_effect = transcribe
    await handler(event, env.ctx)
    replies.transcribe_voice.assert_awaited_once()
    replies.draft_reply.assert_not_called()
    assert env.db.memory.count_messages(CONTACT) == 0


@pytest.mark.parametrize("business", [False, True])
@pytest.mark.parametrize("voice", [False, True])
async def test_discover_approve_revoke_and_clear(env, business, voice):
    handler = (
        business_message_handler
        if business
        else (private_voice_message if voice else private_text_message)
    )
    event = update(business=business, voice=voice)
    await handler(event, env.ctx)
    assert env.api.get("/api/admin/users").json() == []
    (chat,) = env.api.get(DISCOVERED).json()
    assert chat == {
        "user_id": CONTACT,
        "display_name": "Test contact",
        "source": "business" if business else "direct",
        "discovered_at": chat["discovered_at"],
    }
    assert chat["discovered_at"].endswith("+00:00")
    assert env.db.profiles.get_profile(CONTACT) is None
    assert env.db.business.get_chat(CONTACT) is None
    assert env.db.memory.count_messages(CONTACT) == 0
    assert env.status.list() == []
    replies = env.data["reply_service"]
    replies.draft_reply.assert_not_called()
    if voice:
        event.effective_message.voice.get_file.assert_not_called()
    approve(env)
    approve(env)
    assert env.api.get(DISCOVERED).json() == []
    assert len(env.api.get("/api/admin/users").json()) == 1
    await handler(event, env.ctx)
    assert env.db.memory.count_messages(CONTACT) == 1
    assert env.data["suggestions_service"].count_pending() == 1
    env.data["settings_service"].set_business_reply_mode(CONTACT, "off")
    await handler(event, env.ctx)
    assert replies.draft_reply.await_count == 1
    revoke(env)
    assert env.api.get("/api/admin/suggestions").json() == []
    assert env.api.get(DISCOVERED).json() == [chat]
    count = env.db.memory.count_messages(CONTACT)
    env.data["settings_service"].set_business_reply_mode(CONTACT, "suggest")
    await handler(event, env.ctx)
    assert env.api.get(HISTORY).json()["total"] == count
    assert replies.draft_reply.await_count == 1
    assert replies.transcribe_voice.await_count == int(voice)
    event.effective_message.reply_text.assert_not_called()
    env.ctx.bot.send_message.assert_not_called()
    memory = env.data["memory_service"]
    memory.set_summary(CONTACT, "summary", covered_count=1)
    memory.add_message_embedding(memory.recent_messages(CONTACT)[0].id, CONTACT, b"vector")
    memory.record_user_message(100000003, "Other")
    assert env.api.delete(HISTORY).json() == {"cleared": True}
    assert memory.count_messages(CONTACT) == 0
    assert memory.get_summary(CONTACT) is None
    assert memory.list_embeddings_for_user(CONTACT) == []
    assert memory.count_messages(100000003) == 1
    assert env.api.get("/api/admin/users").json() == []


async def test_start_and_owner_business_message_are_discovery_only(env):
    event = update(text="/start")
    with pytest.raises(ApplicationHandlerStop):
        await guard_contact_command(event, env.ctx)
    await start(event, env.ctx)
    event.effective_message.reply_text.assert_not_called()
    first = env.api.get(DISCOVERED).json()
    assert first[0]["source"] == "start"
    await business_message_handler(update(business=True, owner=True), env.ctx)
    assert env.api.get(DISCOVERED).json() == first
    assert env.db.memory.count_messages(CONTACT) == 0
    assert env.db.profiles.get_profile(CONTACT) is None
    assert env.db.settings.get_user_settings(CONTACT) is None
    approve(env)
    await business_message_handler(update(business=True, owner=True), env.ctx)
    (message,) = env.data["memory_service"].recent_messages(CONTACT)
    assert message.authored_by == "owner"
    env.data["reply_service"].draft_reply.assert_not_called()


def test_signed_owner_only_and_known_contacts_only(env):
    env.data["contact_access"].discover(CONTACT, "Test", "direct")
    for auth, expected in [("invalid", 401), (_build_init_data(env.token, CONTACT), 403)]:
        headers = {"X-Telegram-Init-Data": auth}
        assert env.api.get(DISCOVERED, headers=headers).status_code == expected
        assert env.api.put(APPROVAL, headers=headers).status_code == expected
        assert env.api.delete(APPROVAL, headers=headers).status_code == expected
        assert env.api.delete(HISTORY, headers=headers).status_code == expected
    for invalid in [OWNER, -1, 0, 100000099]:
        assert env.api.put(f"/api/admin/users/{invalid}/approval").status_code == 404
    assert env.api.post(f"/api/admin/users/{CONTACT}/memory/rebuild").status_code == 403
    assert (
        env.api.post(
            "/api/admin/shadow-reviews",
            json={"user_id": CONTACT, "candidate_id": "test", "message_text": "synthetic"},
        ).status_code
        == 403
    )
    assert env.db.contacts.approval(CONTACT) is None


async def test_revoked_contact_cannot_use_old_button_or_self_service_api(env):
    env.data["contact_access"].discover(CONTACT, "Test", "direct")
    approve(env)
    revoke(env)
    event = update()
    event.callback_query = SimpleNamespace(data="mood:5", answer=AsyncMock(), message=None)
    await mood_callback(event, env.ctx)
    assert not env.data["mood_service"].recent_entries(CONTACT, limit=1)
    headers = {"X-Telegram-Init-Data": _build_init_data(env.token, CONTACT)}
    for path in ("profile", "mood", "memory"):
        assert env.api.get(f"/api/{path}", headers=headers).status_code == 403
    assert env.db.profiles.get_profile(CONTACT) is None


async def test_revocation_during_remember_stops_indexing(env):
    env.data["contact_access"].discover(CONTACT, "Test", "direct")
    approve(env)
    event = update(text="/remember Synthetic note")
    env.ctx.args = ["Synthetic", "note"]
    await guard_contact_command(event, env.ctx)

    async def revoke_during_embedding(text):
        revoke(env)
        approve(env)
        return b"vector"

    rag = env.data["rag_service"]
    rag.chunk_size = 3
    rag.embedding_service.embed = AsyncMock(side_effect=revoke_during_embedding)
    await remember_command(event, env.ctx)
    rag.embedding_service.embed.assert_awaited_once()
    assert env.db.documents.list_chunks(CONTACT) == []
    event.effective_message.reply_text.assert_not_called()


@pytest.mark.parametrize("started", [False, True])
async def test_revocation_cancels_shadow_review(env, started):
    access = env.data["contact_access"]
    access.discover(CONTACT, "Test", "direct")
    approve(env)

    async def delayed(*args):
        revoke(env)
        approve(env)
        return {"assembled_messages": [], "reply": "stale"}

    baseline = SimpleNamespace(preview_reply=AsyncMock(side_effect=delayed))
    candidate = SimpleNamespace(generate_shadow=AsyncMock())
    service = ShadowReviewService(
        env.db.shadow_reviews, baseline, candidate, env.db.background_jobs, access
    )
    review = service.queue(CONTACT, "test", "Synthetic review")
    if not started:
        revoke(env)
        approve(env)
    await service.run(review.id)
    assert baseline.preview_reply.await_count == int(started)
    candidate.generate_shadow.assert_not_called()
    assert env.db.shadow_reviews.get(review.id).status == "cancelled"


async def test_revocation_discards_old_debounce_even_after_reapproval(env):
    env.data["contact_access"].discover(CONTACT, "Test", "direct")
    approve(env)
    debounce = env.data["reply_debounce_service"]
    debounce.delay_seconds = 60
    await private_text_message(update(text="Old"), env.ctx)
    assert env.status.get(CONTACT).status == "queued"
    revoke(env)
    assert env.status.get(CONTACT) is None
    approve(env)
    await private_text_message(update(text="New"), env.ctx)
    await debounce.flush_now(CONTACT)
    assert [m.content for m in env.db.memory.list_messages(CONTACT)] == ["New"]
    await private_text_message(update(text="Pending"), env.ctx)
    revoke(env)
    await debounce.flush_now(CONTACT)
    assert env.db.memory.count_messages(CONTACT) == 1
    assert env.data["reply_service"].draft_reply.await_count == 1


@pytest.mark.parametrize("business", [False, True])
@pytest.mark.parametrize("voice", [False, True])
async def test_revoke_during_generation_discards_result(env, business, voice):
    env.data["contact_access"].discover(CONTACT, "Test", "direct")
    approve(env)

    async def delayed(*args, **kwargs):
        revoke(env)
        approve(env)
        return "stale"

    env.data["reply_service"].draft_reply.side_effect = delayed
    event = update(business=business, voice=voice)
    handler = (
        business_message_handler
        if business
        else (private_voice_message if voice else private_text_message)
    )
    await handler(event, env.ctx)
    env.data["reply_service"].draft_reply.assert_awaited_once()
    assert env.data["suggestions_service"].count_pending() == 0
    assert env.status.list() == []
    event.effective_message.reply_text.assert_not_called()


@pytest.mark.parametrize("started", [False, True])
async def test_revocation_blocks_queued_and_inflight_learning(env, started):
    env.data["contact_access"].discover(CONTACT, "Test", "direct")
    approve(env)
    release = asyncio.Event()
    calls = []

    async def complete(*args, purpose, **kwargs):
        calls.append(purpose)
        await release.wait()
        return '{"city":"Test"}' if purpose == "facts" else "learned"

    async def embed(*args):
        calls.append("index")
        await release.wait()
        return b"vector"

    summary, facts, style, recall = (
        env.data[name]
        for name in ("summary_service", "facts_service", "style_service", "recall_service")
    )
    for service in (summary, facts, style):
        service.enabled = True
        service.refresh_interval = 1
        service.llm_service.complete = complete
    summary.window_size = 1
    recall.enabled = True
    recall.min_chars = 1
    recall.embedding_service.embed = embed
    env.data["settings_service"].set_style_learning(CONTACT, True)
    env.data["memory_service"].record_user_message(CONTACT, "Earlier")
    await private_text_message(update(), env.ctx)
    await business_message_handler(update(business=True, owner=True), env.ctx)
    tasks = [task for svc in (summary, facts, style, recall) for task in svc._tasks]
    if started:
        await asyncio.sleep(0)
        assert set(calls) == {"facts", "style", "summary", "index"}
    revoke(env)
    approve(env)
    release.set()
    await asyncio.gather(*tasks)
    if not started:
        assert calls == []
    assert env.db.facts.get_meta(CONTACT) is None
    assert env.db.facts.get_facts(CONTACT) == []
    assert env.db.memory.get_style_profile(CONTACT) is None
    assert env.db.memory.get_summary(CONTACT) is None
    assert env.db.memory.list_embeddings_for_user(CONTACT) == []
    assert env.db.memory.get_recall_watermark(CONTACT) == 0
