"""Resumable re-embedding after the embedding model changes (WI-2.2).

Not one long-running job: each durable-job invocation embeds one small batch and, if more work
remains, enqueues the next batch as its own job with its own idempotency key. If a batch's process
crashes partway through, the durable-job framework's own lease and retry already resume that exact
batch — nothing here needs its own crash-recovery bookkeeping. Two independent sweeps share this
one job type (``JOB_TYPE``), distinguished by ``payload["kind"]``:

- ``"conversation"``: :data:`app.database.schema.conversation_message_embeddings`, one sweep per
  ``scope`` ("contact" recall and "assistant" history share the table, per WI-1.7);
- ``"assistant_memory"``: :data:`app.database.schema.assistant_memories`.

A vector is "stale" when its recorded ``embedding_model`` is missing or does not match the target
model. Legacy rows recorded before this column existed are ``NULL`` and so are swept once on the
first run — the correct one-time backfill of provenance. ``start()`` is called from the bot
process (a `/repair reembed` trigger, cheap: it only enqueues); ``process_batch`` is the durable-job
handler, registered only in the API/worker process.
"""

from __future__ import annotations

import logging
from typing import Any

from app.services.contact_access import ContactAccess

logger = logging.getLogger(__name__)

JOB_TYPE = "reembed_index"
DEFAULT_BATCH_SIZE = 50
CONVERSATION_SCOPES = ("contact", "assistant")


class AssistantReembedService:
    def __init__(
        self,
        *,
        memory_repository: Any,
        assistant_memories_repository: Any,
        embedding_service: Any,
        background_jobs: Any,
        contacts: ContactAccess,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        self.memory_repository = memory_repository
        self.assistant_memories_repository = assistant_memories_repository
        self.embedding_service = embedding_service
        self.background_jobs = background_jobs
        self.batch_size = batch_size
        self.contacts = contacts

    def start(self, target_model: str | None = None) -> list[str]:
        """Enqueue the first batch of every sweep. Returns the idempotency keys used.

        Safe to call more than once: a sweep already enqueued for this exact model and starting
        point is returned unchanged (the durable job store's own idempotency-key uniqueness), so
        a repeated ``/repair reembed`` for an unchanged model is a no-op, not a restart.
        """

        model = target_model or self.embedding_service.model
        keys = [
            self._enqueue_conversation(scope, model, after_id=0) for scope in CONVERSATION_SCOPES
        ]
        keys.append(self._enqueue_memory(model, after_id=0))
        return keys

    def _enqueue_conversation(self, scope: str, target_model: str, *, after_id: int) -> str:
        key = f"{JOB_TYPE}:conversation:{scope}:{target_model}:{after_id}"
        self.background_jobs.enqueue(
            JOB_TYPE,
            {
                "kind": "conversation",
                "scope": scope,
                "target_model": target_model,
                "after_id": after_id,
            },
            idempotency_key=key,
        )
        return key

    def _enqueue_memory(self, target_model: str, *, after_id: int) -> str:
        key = f"{JOB_TYPE}:assistant_memory:{target_model}:{after_id}"
        self.background_jobs.enqueue(
            JOB_TYPE,
            {"kind": "assistant_memory", "target_model": target_model, "after_id": after_id},
            idempotency_key=key,
        )
        return key

    async def process_batch(self, payload: dict[str, Any]) -> None:
        """The durable-job handler: one batch, then chain to the next if there is more."""

        kind = payload.get("kind")
        target_model = payload["target_model"]
        after_id = int(payload.get("after_id", 0))
        if kind == "conversation":
            await self._process_conversation_batch(payload["scope"], target_model, after_id)
        elif kind == "assistant_memory":
            await self._process_memory_batch(target_model, after_id)
        else:
            raise ValueError(f"Unknown reembed kind: {kind!r}")

    async def _process_conversation_batch(
        self, scope: str, target_model: str, after_id: int
    ) -> None:
        # A removal and subsequent re-add must not revive the rest of an old batch.
        with self.contacts.repository.lock:
            rows = self.memory_repository.list_stale_embeddings(
                scope=scope, target_model=target_model, after_id=after_id, limit=self.batch_size
            )
            grants = {
                user_id: self.contacts.grant(user_id)
                for user_id in {row[1] for row in rows}
                if scope == "contact"
            }
        if not rows:
            logger.info(
                "Re-embed: conversation sweep (%s) is complete under %s", scope, target_model
            )
            return
        next_after_id = after_id
        for message_id, user_id, content in rows:
            next_after_id = max(next_after_id, message_id)
            if scope == "contact":
                grant = grants[user_id]
                if grant is None or not grant.current():
                    continue
                embedding = await self.embedding_service.embed(content)
                with grant.repository.lock:
                    if grant.current():
                        self._save_vector(message_id, embedding, target_model)
            else:
                embedding = await self.embedding_service.embed(content)
                self._save_vector(message_id, embedding, target_model)
        if len(rows) == self.batch_size:
            self._enqueue_conversation(scope, target_model, after_id=next_after_id)

    def _save_vector(self, message_id: int, embedding: bytes, target_model: str) -> None:
        self.memory_repository.update_embedding(
            message_id,
            embedding=embedding,
            embedding_model=target_model,
            embedding_dim=len(embedding) // 4,
        )

    async def _process_memory_batch(self, target_model: str, after_id: int) -> None:
        rows = self.assistant_memories_repository.list_stale(
            target_model=target_model, after_id=after_id, limit=self.batch_size
        )
        if not rows:
            logger.info("Re-embed: assistant memory sweep is complete under %s", target_model)
            return
        next_after_id = after_id
        for memory in rows:
            embedding = await self.embedding_service.embed(memory.content)
            self.assistant_memories_repository.update_embedding(
                memory.owner_id,
                memory.id,
                embedding=embedding,
                embedding_model=target_model,
                embedding_dim=len(embedding) // 4,
            )
            next_after_id = max(next_after_id, memory.id)
        if len(rows) == self.batch_size:
            self._enqueue_memory(target_model, after_id=next_after_id)
