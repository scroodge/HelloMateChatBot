"""Assistant rows never leak into contact statistics, rosters, exports or learning (WI-1.7 step 1).

Assistant history lives under a negative key. These tests insert assistant-keyed rows into every
place that could count or expose them and check that contact-side code neither counts, lists,
exports nor writes them.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.db import Database
from app.services.assistant_scope import (
    ASSISTANT_KEY_BASE,
    AssistantScopeError,
    assistant_key,
    ensure_assistant_key,
    ensure_contact_key,
    is_assistant_key,
)
from app.services.assistant_service import AssistantService
from app.services.contact_facts_service import ContactFactsService
from app.services.examples_service import ContactExamplesService
from app.services.memory_service import MemoryService
from app.services.profile_service import ProfileService
from app.services.recall_service import RecallService
from app.services.settings_service import SettingsService
from tests.test_admin_roster import _make_client

CONTACT = 555000001
KEY = assistant_key(7)  # an assistant profile's conversation key


# -- the helpers -------------------------------------------------------------------------


def test_the_key_is_negative_and_matches_the_assistant_service() -> None:
    assert KEY == -(ASSISTANT_KEY_BASE + 7) < 0
    assert AssistantService.memory_key(7) == KEY


@pytest.mark.parametrize(
    ("user_id", "expected"),
    [(KEY, True), (-1, True), (0, True), (1, False), (CONTACT, False)],
)
def test_is_assistant_key(user_id, expected) -> None:
    assert is_assistant_key(user_id) is expected


def test_ensure_contact_key_passes_contacts_and_refuses_assistant_keys() -> None:
    assert ensure_contact_key(CONTACT) == CONTACT
    for bad in (KEY, -5, 0):
        with pytest.raises(AssistantScopeError):
            ensure_contact_key(bad)


def test_ensure_assistant_key_is_the_mirror_image() -> None:
    for good in (KEY, -5, 0):
        assert ensure_assistant_key(good) == good
    with pytest.raises(AssistantScopeError):
        ensure_assistant_key(CONTACT)


# -- fixtures ----------------------------------------------------------------------------


@pytest.fixture()
def db(tmp_path):
    with Database(f"sqlite:///{tmp_path / 'scope.db'}") as database:
        yield database


def seed(db: Database) -> None:
    """One contact and one assistant thread, written the way the code writes them."""

    memory = MemoryService(db.memory)
    memory.record_user_message(CONTACT, "привет, я контакт")
    memory.record_user_message(KEY, "это разговор с ассистентом")
    contact_message = memory.recent_messages(CONTACT)[-1]
    assistant_message = memory.recent_messages(KEY)[-1]
    # Below the service guard on purpose: what would a leak look like in the counts?
    db.memory.add_message_embedding(contact_message.id, CONTACT, b"\x00" * 16)
    db.memory.add_message_embedding(assistant_message.id, KEY, b"\x00" * 16)
    db.events.record(CONTACT, "message_received")
    db.events.record(KEY, "message_received")
    db.examples.add_example(CONTACT, "вопрос", "ответ")
    db.examples.add_example(KEY, "вопрос", "ответ")


# -- the scope column is set at write time (WI-1.7 step 2) -------------------------------


def test_messages_and_embeddings_get_the_right_scope_at_write_time(db) -> None:
    from sqlalchemy import select

    from app.database.schema import conversation_message_embeddings, conversation_messages

    seed(db)
    with db.engine.connect() as conn:
        scopes = {
            row.user_id: row.scope
            for row in conn.execute(
                select(conversation_messages.c.user_id, conversation_messages.c.scope)
            )
        }
        embedding_scopes = {
            row.user_id: row.scope
            for row in conn.execute(
                select(
                    conversation_message_embeddings.c.user_id,
                    conversation_message_embeddings.c.scope,
                )
            )
        }
    assert scopes == {CONTACT: "contact", KEY: "assistant"}
    assert embedding_scopes == {CONTACT: "contact", KEY: "assistant"}


def test_the_assistant_only_wrapper_methods_refuse_a_contact_id(db) -> None:
    memory = MemoryService(db.memory)
    memory.record_user_message(CONTACT, "привет")
    message = memory.recent_messages(CONTACT)[-1]
    with pytest.raises(AssistantScopeError):
        memory.add_assistant_message_embedding(message.id, CONTACT, b"\x00" * 16)
    with pytest.raises(AssistantScopeError):
        memory.set_assistant_recall_watermark(CONTACT, message.id)
    with pytest.raises(AssistantScopeError):
        memory.list_unindexed_assistant_messages(CONTACT, after_id=0, limit=10, min_chars=1)
    with pytest.raises(AssistantScopeError):
        memory.list_assistant_embeddings(CONTACT)
    with pytest.raises(AssistantScopeError):
        memory.list_assistant_messages_by_ids(CONTACT, {message.id})
    with pytest.raises(AssistantScopeError):
        memory.list_assistant_messages_around(CONTACT, message.id, before=1, after=1)
    with pytest.raises(AssistantScopeError):
        memory.clear_assistant_history(CONTACT)
    assert memory.recent_messages(CONTACT) != []  # the guard fired before anything was touched


def test_the_assistant_only_wrapper_methods_work_for_an_assistant_key(db) -> None:
    memory = MemoryService(db.memory)
    message = memory.record_user_message(KEY, "разговор с ассистентом длиной в предложение")
    memory.add_assistant_message_embedding(message.id, KEY, b"\x00" * 16)
    memory.set_assistant_recall_watermark(KEY, message.id)
    assert memory.get_assistant_recall_watermark(KEY) == message.id
    assert memory.list_assistant_embeddings(KEY) == [(message.id, b"\x00" * 16)]
    assert [m.id for m in memory.list_assistant_messages_by_ids(KEY, {message.id})] == [message.id]
    memory.clear_assistant_history(KEY)
    assert memory.recent_messages(KEY) == [] and memory.list_assistant_embeddings(KEY) == []


# -- statistics count contacts only ------------------------------------------------------


def test_recall_index_stats_ignore_assistant_rows(db) -> None:
    seed(db)
    assert MemoryService(db.memory).recall_index_stats() == (1, 1)


def test_event_statistics_ignore_assistant_rows(db) -> None:
    seed(db)
    assert db.events.count_by_type("message_received") == 1
    assert db.events.counts_per_user("message_received") == {CONTACT: 1}
    assert db.events.type_counts() == {"message_received": 1}


def test_example_statistics_ignore_assistant_rows(db) -> None:
    seed(db)
    assert ContactExamplesService(db.examples).global_stats() == (1, 1)


def test_rosters_list_contacts_only(db) -> None:
    profiles = ProfileService(db.profiles, "Europe/Minsk")
    profiles.get_or_create_profile(CONTACT)
    profiles.get_or_create_profile(KEY)
    settings = SettingsService(db.settings, "ru", 9)
    settings.set_language(CONTACT, "en")
    settings.set_language(KEY, "en")
    assert [p.user_id for p in profiles.list_profiles()] == [CONTACT]
    assert {s.user_id for s in settings.list_all_user_settings()} == {CONTACT}


# -- contact-side features refuse to write under an assistant key -------------------------


@pytest.mark.asyncio
async def test_contact_side_writes_refuse_assistant_keys(db) -> None:
    memory = MemoryService(db.memory)
    with pytest.raises(AssistantScopeError):
        memory.add_message_embedding(1, KEY, b"\x00")
    with pytest.raises(AssistantScopeError):
        memory.set_recall_watermark(KEY, 5)
    with pytest.raises(AssistantScopeError):
        memory.set_summary(KEY, "сводка")
    with pytest.raises(AssistantScopeError):
        memory.set_style_profile(KEY, "стиль")
    with pytest.raises(AssistantScopeError):
        ContactExamplesService(db.examples).add_example(KEY, "в", "о")
    facts = ContactFactsService(
        repository=db.facts,
        memory_service=memory,
        llm_service=MagicMock(),
        settings_service=SettingsService(db.settings, "ru", 9),
        refresh_interval=1,
        enabled=True,
    )
    with pytest.raises(AssistantScopeError):
        await facts.set_fact(KEY, "city", "Минск")
    assert db.facts.get_facts(KEY) == []


def test_the_same_writes_work_for_a_real_contact(db) -> None:
    memory = MemoryService(db.memory)
    memory.record_user_message(CONTACT, "привет")
    message = memory.recent_messages(CONTACT)[-1]
    memory.add_message_embedding(message.id, CONTACT, b"\x00" * 16)
    memory.set_recall_watermark(CONTACT, message.id)
    memory.set_summary(CONTACT, "сводка")
    memory.set_style_profile(CONTACT, "стиль")
    ContactExamplesService(db.examples).add_example(CONTACT, "в", "о")
    assert memory.get_recall_watermark(CONTACT) == message.id


@pytest.mark.asyncio
async def test_recall_and_extraction_do_nothing_for_an_assistant_key(db) -> None:
    memory = MemoryService(db.memory)
    memory.record_user_message(KEY, "длинное сообщение для индексации " * 3)
    embedding = MagicMock()
    embedding.embed = AsyncMock(return_value=b"\x00" * 16)
    recall = RecallService(
        memory_service=memory,
        embedding_service=embedding,
        window_size=20,
        top_k=3,
        min_chars=1,
        min_score=0.0,
        backfill_batch=50,
        enabled=True,
    )
    await recall.maybe_index(KEY)
    assert await recall.retrieve(KEY, "запрос") == ""
    embedding.embed.assert_not_awaited()  # nothing was even sent to the embedding model
    assert memory.recall_index_stats() == (0, 0)

    llm = MagicMock()
    llm.complete = AsyncMock(return_value="{}")
    facts = ContactFactsService(
        repository=db.facts,
        memory_service=memory,
        llm_service=llm,
        settings_service=SettingsService(db.settings, "ru", 9),
        refresh_interval=1,
        enabled=True,
    )
    await facts.maybe_extract(KEY)
    llm.complete.assert_not_awaited()


# -- the admin API never addresses an assistant thread as a contact ------------------------


@pytest.fixture()
def api(db):
    client, profiles, _ = _make_client(db)
    seed(db)
    profiles.get_or_create_profile(CONTACT)
    profiles.get_or_create_profile(KEY)
    db.contacts.discover(CONTACT, None, "direct")
    assert client.put(f"/api/admin/users/{CONTACT}/approval").status_code == 200
    return client


def test_the_roster_and_stats_show_contacts_only(api) -> None:
    users = api.get("/api/admin/users").json()
    assert [u["user_id"] for u in users] == [CONTACT]

    stats = api.get("/api/admin/stats").json()
    assert stats["recall"] == {"indexed_messages": 1, "indexed_contacts": 1}
    assert stats["examples"] == {"total": 1, "contacts": 1}
    assert [c["user_id"] for c in stats["contacts"]] == [CONTACT]
    assert stats["totals"] == {"message_received": 1}


@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("GET", ""),
        ("GET", "/messages"),
        ("GET", "/export"),
        ("POST", "/export/send"),
        ("GET", "/facts"),
        ("DELETE", "/facts"),
        ("GET", "/examples"),
        ("DELETE", "/examples"),
        ("PUT", "/persona"),
        ("PUT", "/settings"),
        ("DELETE", "/style"),
        ("POST", "/memory/rebuild"),
    ],
)
def test_an_assistant_key_is_not_a_contact_id_in_any_users_route(api, method, suffix) -> None:
    response = api.request(method, f"/api/admin/users/{KEY}{suffix}", json={})
    assert response.status_code == 404, (method, suffix, response.text)


def test_the_assistant_thread_is_untouched_by_those_rejections(api, db) -> None:
    api.delete(f"/api/admin/users/{KEY}/facts")
    api.delete(f"/api/admin/users/{KEY}/examples")
    memory = MemoryService(db.memory)
    assert [m.content for m in memory.recent_messages(KEY)] == ["это разговор с ассистентом"]
    assert db.examples.count_examples(KEY) == 1


@pytest.mark.parametrize("bad_id", [KEY, -1, 0])
def test_request_bodies_with_a_non_contact_id_are_rejected(api, bad_id) -> None:
    persona = api.post("/api/admin/persona/test", json={"user_id": bad_id, "message": "привет"})
    proposal = api.post(
        "/api/admin/learning-proposals",
        json={"user_id": bad_id, "kind": "fact", "payload": {"key": "city", "value": "Минск"}},
    )
    review = api.post(
        "/api/admin/shadow-reviews",
        json={"user_id": bad_id, "candidate_id": "c", "message_text": "привет"},
    )
    assert persona.status_code == proposal.status_code == review.status_code == 422


def test_a_real_contact_is_still_served(api) -> None:
    assert api.get(f"/api/admin/users/{CONTACT}").status_code == 200
    assert api.get(f"/api/admin/users/{CONTACT}/messages").status_code == 200
    assert api.get(f"/api/admin/users/{CONTACT}/facts").status_code == 200
