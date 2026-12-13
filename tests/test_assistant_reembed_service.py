"""Resumable re-embedding after the embedding model changes (WI-2.2)."""

from __future__ import annotations

import struct
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from app.database.db import Database
from app.database.schema import conversation_message_embeddings as embeddings_table
from app.models.memory import ConversationMessage
from app.services.assistant_reembed_service import (
    DEFAULT_BATCH_SIZE,
    JOB_TYPE,
    AssistantReembedService,
)
from app.services.contact_access import ContactAccess

CONTACT_A = 555000001
ASSISTANT_KEY = -(10_000_000_000_000 + 7)
OWNER = 100000001
NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


def vec(n: int) -> bytes:
    return struct.pack(f"{n}f", *([1.0] * n))


def make_embedder(model: str = "new-model", dim: int = 4):
    embedder = MagicMock()
    embedder.model = model
    embedder.embed = AsyncMock(return_value=vec(dim))
    return embedder


@pytest.fixture()
def env(tmp_path):
    with Database(f"sqlite:///{tmp_path / 'reembed.db'}") as db:
        embedder = make_embedder()
        contacts = ContactAccess(db.contacts, {OWNER})
        contacts.discover(CONTACT_A, "Test", "direct")
        assert contacts.decide(OWNER, CONTACT_A, approve=True)
        service = AssistantReembedService(
            contacts=contacts,
            memory_repository=db.memory,
            assistant_memories_repository=db.assistant_memories,
            embedding_service=embedder,
            background_jobs=db.background_jobs,
            batch_size=2,
        )
        yield service, embedder, db


def seed_message(db, *, user_id: int, content: str = "текст") -> int:
    """A message with an (unmodeled, stale) embedding — ``add_message_embedding`` infers scope

    from the sign of ``user_id`` at the repository level.
    """

    message = db.memory.add_message(
        ConversationMessage(user_id=user_id, role="user", content=content, created_at=NOW)
    )
    db.memory.add_message_embedding(message.id, user_id, vec(3))
    return message.id


def seed_memory(db, *, owner_id: int = OWNER, content: str = "факт") -> int:
    """A stale (never embedded) assistant memory."""

    return db.assistant_memories.insert(
        owner_id=owner_id,
        content=content,
        category=None,
        permanence="transient",
        source="auto_captured",
        now=NOW,
    )


def embedding_models(db) -> dict[int, str | None]:
    with db.engine.connect() as conn:
        rows = conn.execute(
            select(embeddings_table.c.message_id, embeddings_table.c.embedding_model)
        ).all()
    return {row.message_id: row.embedding_model for row in rows}


# -- start() -----------------------------------------------------------------------------


def test_start_enqueues_a_job_per_scope_and_for_memories(env) -> None:
    service, embedder, db = env
    keys = service.start("new-model")
    assert len(keys) == 3
    for key in keys:
        job = db.background_jobs.get_by_idempotency_key(key)
        assert job is not None and job.job_type == JOB_TYPE and job.status == "pending"
    kinds = {db.background_jobs.get_by_idempotency_key(k).payload["kind"] for k in keys}
    assert kinds == {"conversation", "assistant_memory"}


def test_start_uses_the_embedding_services_own_model_by_default(env) -> None:
    service, embedder, db = env
    embedder.model = "bge-m3"
    (key,) = [k for k in service.start() if "assistant_memory" in k]
    assert db.background_jobs.get_by_idempotency_key(key).payload["target_model"] == "bge-m3"


def test_start_twice_for_the_same_model_does_not_duplicate(env) -> None:
    service, _, db = env
    first_ids = {db.background_jobs.get_by_idempotency_key(k).id for k in service.start("m")}
    second_ids = {db.background_jobs.get_by_idempotency_key(k).id for k in service.start("m")}
    assert first_ids == second_ids  # the same three job rows, not six


# -- conversation batches ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reembed_filters_history_before_loading_and_honors_revocation(env) -> None:
    service, embedder, db = env
    seed_message(db, user_id=100000002, content="Unapproved")
    seed_message(db, user_id=CONTACT_A, content="First")
    seed_message(db, user_id=CONTACT_A, content="Second")
    rows = db.memory.list_stale_embeddings(
        scope="contact", target_model="new-model", after_id=0, limit=2
    )
    assert [row[2] for row in rows] == ["First", "Second"]

    async def revoke_and_readd(text):
        assert service.contacts.decide(OWNER, CONTACT_A, approve=False)
        assert service.contacts.decide(OWNER, CONTACT_A, approve=True)
        return vec(4)

    embedder.embed.side_effect = revoke_and_readd
    await service.process_batch(
        {"kind": "conversation", "scope": "contact", "target_model": "new-model", "after_id": 0}
    )
    embedder.embed.assert_awaited_once_with("First")
    assert set(embedding_models(db).values()) == {None}


@pytest.mark.asyncio
async def test_conversation_batch_reembeds_stale_rows_and_chains_when_the_batch_is_full(
    env,
) -> None:
    service, embedder, db = env
    ids = [seed_message(db, user_id=CONTACT_A) for _ in range(3)]

    await service.process_batch(
        {"kind": "conversation", "scope": "contact", "target_model": "new-model", "after_id": 0}
    )

    models = embedding_models(db)
    assert models[ids[0]] == "new-model" and models[ids[1]] == "new-model"
    assert models[ids[2]] is None  # the third is still stale: the batch was only 2 wide

    chained = db.background_jobs.get_by_idempotency_key(
        f"{JOB_TYPE}:conversation:contact:new-model:{ids[1]}"
    )
    assert chained is not None and chained.payload["after_id"] == ids[1]


@pytest.mark.asyncio
async def test_conversation_batch_does_not_chain_when_the_sweep_is_complete(env) -> None:
    service, embedder, db = env
    seed_message(db, user_id=CONTACT_A)  # one row only, batch_size=2: never fills a batch

    await service.process_batch(
        {"kind": "conversation", "scope": "contact", "target_model": "new-model", "after_id": 0}
    )

    assert db.background_jobs.stats().get("pending", 0) == 0


@pytest.mark.asyncio
async def test_conversation_batch_only_touches_its_own_scope(env) -> None:
    service, embedder, db = env
    seed_message(db, user_id=CONTACT_A)
    seed_message(db, user_id=ASSISTANT_KEY)

    await service.process_batch(
        {"kind": "conversation", "scope": "contact", "target_model": "new-model", "after_id": 0}
    )

    with db.engine.connect() as conn:
        rows = conn.execute(
            select(embeddings_table.c.user_id, embeddings_table.c.embedding_model)
        ).all()
    by_user = {row.user_id: row.embedding_model for row in rows}
    assert by_user[CONTACT_A] == "new-model"
    assert by_user[ASSISTANT_KEY] is None


@pytest.mark.asyncio
async def test_a_row_already_under_the_target_model_is_left_alone(env) -> None:
    service, embedder, db = env
    message_id = seed_message(db, user_id=CONTACT_A)
    db.memory.update_embedding(
        message_id, embedding=vec(3), embedding_model="new-model", embedding_dim=3
    )

    await service.process_batch(
        {"kind": "conversation", "scope": "contact", "target_model": "new-model", "after_id": 0}
    )

    embedder.embed.assert_not_awaited()


@pytest.mark.asyncio
async def test_conversation_batch_resumes_from_the_chained_payload(env) -> None:
    """The end-to-end resume: process the first batch, then the chained one, until done."""

    service, embedder, db = env
    ids = [seed_message(db, user_id=CONTACT_A) for _ in range(3)]

    payload = {
        "kind": "conversation",
        "scope": "contact",
        "target_model": "new-model",
        "after_id": 0,
    }
    await service.process_batch(payload)
    chained = db.background_jobs.get_by_idempotency_key(
        f"{JOB_TYPE}:conversation:contact:new-model:{ids[1]}"
    )
    await service.process_batch(chained.payload)  # simulates the worker picking it up later

    assert set(embedding_models(db).values()) == {"new-model"}
    # No more stale rows: the sweep is complete (a leftover "pending" row for the chained batch
    # job itself is just this test calling the handler directly, bypassing the worker's own
    # claim/complete bookkeeping — it says nothing about whether the data work is done).
    assert (
        db.memory.list_stale_embeddings(
            scope="contact", target_model="new-model", after_id=0, limit=10
        )
        == []
    )


# -- dimension change ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_dimension_change_is_recorded_on_the_row(env) -> None:
    service, embedder, db = env
    message_id = seed_message(db, user_id=CONTACT_A)  # the old vector has 3 floats
    embedder.embed = AsyncMock(return_value=vec(8))  # the new model has a different dimension

    await service.process_batch(
        {"kind": "conversation", "scope": "contact", "target_model": "new-model", "after_id": 0}
    )

    with db.engine.connect() as conn:
        dim = conn.execute(
            select(embeddings_table.c.embedding_dim).where(
                embeddings_table.c.message_id == message_id
            )
        ).scalar_one()
    assert dim == 8


# -- assistant memory batches ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_memory_batch_reembeds_stale_memories_and_chains_when_full(env) -> None:
    service, embedder, db = env
    ids = [seed_memory(db, content=f"факт {i}") for i in range(3)]

    await service.process_batch(
        {"kind": "assistant_memory", "target_model": "new-model", "after_id": 0}
    )

    updated = {m.id: m.embedding_model for m in db.assistant_memories.list_active(OWNER)}
    assert updated[ids[0]] == "new-model" and updated[ids[1]] == "new-model"
    assert updated[ids[2]] is None
    chained = db.background_jobs.get_by_idempotency_key(
        f"{JOB_TYPE}:assistant_memory:new-model:{ids[1]}"
    )
    assert chained is not None


@pytest.mark.asyncio
async def test_the_memory_sweep_covers_every_owner(env) -> None:
    """The sweep is a global operator maintenance action, not scoped to one owner."""

    service, embedder, db = env
    seed_memory(db, owner_id=OWNER, content="a")
    seed_memory(db, owner_id=OWNER + 1, content="b")

    await service.process_batch(
        {"kind": "assistant_memory", "target_model": "new-model", "after_id": 0}
    )

    assert {m.embedding_model for m in db.assistant_memories.list_active(OWNER)} == {"new-model"}
    assert {m.embedding_model for m in db.assistant_memories.list_active(OWNER + 1)} == {
        "new-model"
    }


@pytest.mark.asyncio
async def test_a_retired_memory_is_never_reembedded(env) -> None:
    service, embedder, db = env
    memory_id = seed_memory(db, content="устарело")
    db.assistant_memories.retire(OWNER, memory_id, NOW)

    await service.process_batch(
        {"kind": "assistant_memory", "target_model": "new-model", "after_id": 0}
    )

    embedder.embed.assert_not_awaited()


@pytest.mark.asyncio
async def test_memory_batch_does_not_chain_when_the_sweep_is_complete(env) -> None:
    service, embedder, db = env
    seed_memory(db, content="единственный факт")

    await service.process_batch(
        {"kind": "assistant_memory", "target_model": "new-model", "after_id": 0}
    )

    assert db.background_jobs.stats().get("pending", 0) == 0


# -- misc --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unknown_kind_raises_instead_of_silently_doing_nothing(env) -> None:
    service, *_ = env
    with pytest.raises(ValueError):
        await service.process_batch({"kind": "bogus", "target_model": "x"})


def test_the_default_batch_size_is_reasonable() -> None:
    assert DEFAULT_BATCH_SIZE == 50
