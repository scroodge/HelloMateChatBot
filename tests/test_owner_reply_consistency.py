"""Owner review must change the draft, pair and feedback together."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.database.schema import feedback_events, suggestion_outcomes
from app.handlers.business import business_message_handler
from tests.test_config_llm import base_env  # noqa: F401
from tests.test_contact_access import CONTACT, approve, env, revoke, update  # noqa: F401

PAIRS = "/api/admin/owner-reply-pairs"


@pytest.fixture
def chat(env):  # noqa: F811
    env.data["contact_access"].discover(CONTACT, "Test", "business")
    approve(env)
    env.pairs = env.data["owner_reply_pairing_service"]
    env.inbox = env.data["suggestions_service"]
    env.memory = env.data["memory_service"]
    env.draft = env.inbox.record(CONTACT, "Hello", "Draft")
    return env


def owner(chat, text="Real answer"):
    return chat.memory.record_assistant_message(CONTACT, text, authored_by="owner")


def observe(chat):
    pair = chat.pairs.observe_owner_reply(owner(chat))
    assert pair is not None
    return pair.id


def state(chat, pair_id):
    with chat.db.engine.connect() as conn:
        events = conn.scalars(
            select(feedback_events.c.event_type).where(
                feedback_events.c.suggestion_id == chat.draft.id,
                feedback_events.c.event_type == "owner_replied",
            )
        ).all()
        outcomes = conn.scalars(
            select(suggestion_outcomes.c.final_text).where(
                suggestion_outcomes.c.suggestion_id == chat.draft.id
            )
        ).all()
    return (chat.pairs.get(pair_id).status, chat.inbox.get(chat.draft.id).status, events, outcomes)


PENDING = ("pending", "awaiting_review", [], [])
CONFIRMED = ("confirmed", "owner_replied", ["owner_replied"], ["Real answer"])
RETRACTED = ("retracted", "pair_retracted", [], [])


async def test_two_owner_updates_keep_one_review_and_both_messages(chat):
    for text in ("One", "Two"):
        event = update(business=True, owner=True, text=text)
        await business_message_handler(event, chat.ctx)
        event.effective_message.reply_text.assert_not_called()
    assert [m.content for m in chat.db.memory.list_messages(CONTACT)] == ["One", "Two"]
    (pair,) = chat.api.get(PAIRS).json()
    assert pair["owner_reply_text"] == "One"
    assert state(chat, pair["id"]) == PENDING
    chat.ctx.bot.send_message.assert_not_called()


def test_repeated_observation_and_followup_do_not_overwrite_first_reply(chat):
    message = owner(chat)
    pair = chat.pairs.observe_owner_reply(message)
    assert chat.pairs.observe_owner_reply(message) is None
    assert chat.pairs.observe_owner_reply(owner(chat, "Second")) is None
    assert chat.pairs.list_pending() == [pair]
    assert state(chat, pair.id) == PENDING


@pytest.mark.parametrize("author", ["contact", "bot", None])
def test_only_genuine_owner_replies_are_candidates(chat, author):
    msg = chat.memory.record_assistant_message(CONTACT, "Synthetic", authored_by=author)
    assert chat.pairs.observe_owner_reply(msg) is None
    assert chat.pairs.list_pending() == []


def test_confirm_once_and_retract_once_through_api(chat):
    pid = observe(chat)
    path = f"{PAIRS}/{pid}"
    assert chat.api.post(path + "/confirm").json() == {"confirmed": True}
    assert chat.api.post(path + "/confirm").status_code == 409
    assert chat.api.post(path + "/reject", json={}).status_code == 409
    assert state(chat, pid) == CONFIRMED
    assert chat.api.post(path + "/retract", json={}).json() == {"retracted": True}
    assert chat.api.post(path + "/retract", json={}).status_code == 409
    assert state(chat, pid) == RETRACTED
    assert chat.api.get(PAIRS).json() == []


@pytest.mark.parametrize("legacy", [False, True])
def test_replacement_blocks_stale_review_buttons(chat, legacy):
    pid = observe(chat)
    if legacy:
        chat.db.suggestions.set_status(chat.draft.id, "pending")
    new = chat.inbox.record(CONTACT, "Another question", "Another draft")
    for action in ("confirm", "reject"):
        assert chat.api.post(f"{PAIRS}/{pid}/{action}", json={}).status_code == 409
    assert chat.api.get(PAIRS).json() == []
    assert chat.inbox.get(new.id).status == "pending"
    assert state(chat, pid)[2:] == ([], [])


def test_confirmed_pair_can_be_retracted_after_new_draft(chat):
    pid = observe(chat)
    assert chat.pairs.confirm(pid)
    new = chat.inbox.record(CONTACT, "New", "New draft")
    assert chat.pairs.retract(pid)
    assert state(chat, pid) == RETRACTED
    assert chat.inbox.get(new.id).status == "pending"


def test_reject_does_not_create_learning(chat):
    pid = observe(chat)
    assert chat.api.post(f"{PAIRS}/{pid}/reject", json={"reason": "wrong"}).is_success
    assert not chat.pairs.confirm(pid)
    assert state(chat, pid) == ("rejected", "dismissed", [], [])
    assert chat.pairs.get(pid).reason == "wrong"


def test_legacy_pair_with_pending_suggestion_is_reviewable_once(chat):
    pid = observe(chat)
    chat.db.suggestions.set_status(chat.draft.id, "pending")
    assert chat.inbox.count_pending() == 0
    assert chat.api.get("/api/admin/suggestions").json() == []
    assert (
        chat.api.post(f"/api/admin/suggestions/{chat.draft.id}/accept", json={}).status_code == 409
    )
    assert chat.pairs.observe_owner_reply(owner(chat, "Next")) is None
    assert chat.pairs.confirm(pid)
    assert state(chat, pid) == CONFIRMED


@pytest.mark.parametrize("action", ["confirm", "reject"])
def test_revocation_disallows_pending_review(chat, action):
    pid = observe(chat)
    revoke(chat)
    assert chat.api.post(f"{PAIRS}/{pid}/{action}", json={}).status_code == 403
    approve(chat)
    assert chat.api.post(f"{PAIRS}/{pid}/{action}", json={}).status_code == 409
    assert state(chat, pid)[2:] == ([], [])


@pytest.mark.parametrize("action", ["accept", "save", "dismiss", "copy"])
def test_old_inbox_buttons_do_not_modify_a_pair(chat, action):
    pid = observe(chat)
    path = f"/api/admin/suggestions/{chat.draft.id}/{action}"
    assert chat.api.post(path, json={}).status_code == 409
    assert state(chat, pid) == PENDING
    assert chat.db.examples.count_examples(CONTACT) == 0


@pytest.mark.parametrize("retract", [False, True])
def test_storage_failure_leaves_review_retryable(chat, retract):
    pid = observe(chat)
    if retract:
        assert chat.pairs.confirm(pid)
    operation = "DELETE" if retract else "INSERT"
    with chat.db.engine.begin() as conn:
        conn.exec_driver_sql(
            f"CREATE TRIGGER fail_write BEFORE {operation} ON suggestion_outcomes "
            "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
        )
    decide = chat.pairs.retract if retract else chat.pairs.confirm
    with pytest.raises(IntegrityError):
        decide(pid)
    assert state(chat, pid) == (CONFIRMED if retract else PENDING)
    with chat.db.engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER fail_write")
    assert decide(pid)
    assert state(chat, pid) == (RETRACTED if retract else CONFIRMED)


def test_concurrent_confirmation_produces_one_outcome(chat):
    pid = observe(chat)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(chat.pairs.confirm, [pid, pid]))
    assert sorted(results) == [False, True]
    assert state(chat, pid) == CONFIRMED


def test_contact_outside_first_inbox_page_can_still_be_paired(chat):
    for user_id in range(100000010, 100000111):
        chat.db.suggestions.add(user_id, "Other contact", "Unrelated draft")
    pid = observe(chat)
    assert state(chat, pid) == PENDING
    assert chat.inbox.count_pending() == 101
