"""Semantic search over a profile's own message archive (WI-1.4).

Mirrors the contact recall pattern in ``recall_service.py`` (per-message embeddings, a lazy
background backfill keyed by a watermark) but keyed by the assistant's negative memory key and
guarded end to end by :func:`app.services.assistant_scope.ensure_assistant_key`, so it can never
read or index a contact's history. Only the owner's own messages (role "user") are indexed: a
search or an "expand" can never surface something the assistant itself said as if the owner had
said it.

``search`` returns previews (message id, text, score) for a query; ``expand`` returns the
context around one anchor id, for when a preview alone is not enough. Both fail closed: an
unreachable embedding model, or nothing indexed yet, is an empty result, never an exception.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from app.models.memory import ConversationMessage
from app.services.assistant_scope import ensure_assistant_key
from app.services.embedding_service import EmbeddingService, batch_cosine_similarity
from app.services.memory_service import MemoryService

logger = logging.getLogger(__name__)

DEFAULT_TOP_K = 5
# Matches RECALL_MIN_SCORE's documented default (.env.example): the same embedding model backs
# both searches, and a lower floor here let clearly unrelated messages through in practice
# (owner report, 2026-09-27: "расскажи анекдот" and similar noise next to a real match).
DEFAULT_MIN_SCORE = 0.5
DEFAULT_MIN_CHARS = 8
DEFAULT_BACKFILL_BATCH = 200
DEFAULT_CONTEXT_RADIUS = 2


@dataclass(frozen=True, slots=True)
class SearchHit:
    message: ConversationMessage
    score: float


class AssistantHistoryService:
    def __init__(
        self,
        *,
        memory_service: MemoryService,
        embedding_service: EmbeddingService | None,
        top_k: int = DEFAULT_TOP_K,
        min_score: float = DEFAULT_MIN_SCORE,
        min_chars: int = DEFAULT_MIN_CHARS,
        backfill_batch: int = DEFAULT_BACKFILL_BATCH,
    ) -> None:
        self.memory_service = memory_service
        self.embedding_service = embedding_service
        self.top_k = top_k
        self.min_score = min_score
        self.min_chars = min_chars
        self.backfill_batch = backfill_batch
        self._in_progress: set[int] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    def schedule_index(self, key: int) -> None:
        """Fire-and-forget: index new messages of this profile's own history."""

        if self.embedding_service is None:
            return
        try:
            task = asyncio.create_task(self.maybe_index(key))
        except RuntimeError:
            return  # no running loop (e.g. a synchronous test); indexing just waits
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def maybe_index(self, key: int) -> None:
        """Index unindexed messages of this profile, up to ``backfill_batch`` at a time."""

        ensure_assistant_key(key)
        if self.embedding_service is None or key in self._in_progress:
            return
        self._in_progress.add(key)
        try:
            watermark = self.memory_service.get_assistant_recall_watermark(key)
            messages = self.memory_service.list_unindexed_assistant_messages(
                key, after_id=watermark, limit=self.backfill_batch, min_chars=self.min_chars
            )
            if not messages:
                return
            new_watermark = watermark
            for message in messages:
                if message.id is None:
                    continue
                try:
                    embedding = await self.embedding_service.embed(message.content)
                    self.memory_service.add_assistant_message_embedding(message.id, key, embedding)
                    new_watermark = max(new_watermark, message.id)
                except Exception:
                    logger.exception(
                        "Failed to embed assistant history message %s (key %s)", message.id, key
                    )
                    break  # stop on first error; retry next time
            if new_watermark > watermark:
                self.memory_service.set_assistant_recall_watermark(key, new_watermark)
        except Exception:
            logger.exception("Failed to index assistant history for key %s", key)
        finally:
            self._in_progress.discard(key)

    async def search(self, key: int, query: str) -> list[SearchHit]:
        """The best-matching own messages for ``query``, best first. Never raises."""

        ensure_assistant_key(key)
        text = query.strip()
        if self.embedding_service is None or not text:
            return []
        pairs = self.memory_service.list_assistant_embeddings(key)
        if not pairs:
            return []
        try:
            query_embedding = await self.embedding_service.embed(text)
        except Exception:
            logger.warning("Assistant history search: the embedding model is unavailable")
            return []

        # Vectorized (WI-2.6): one batched numpy pass instead of a per-pair Python loop, run off
        # the event loop so a large archive never blocks a chat reply in flight.
        scores = await asyncio.to_thread(
            batch_cosine_similarity, query_embedding, [embedding for _, embedding in pairs]
        )
        scored = sorted(
            (
                (score, message_id)
                for (message_id, _), score in zip(pairs, scores, strict=True)
                if score >= self.min_score
            ),
            reverse=True,
        )[: self.top_k]
        if not scored:
            return []

        by_id = {
            message.id: message
            for message in self.memory_service.list_assistant_messages_by_ids(
                key, {message_id for _, message_id in scored}
            )
        }
        return [
            SearchHit(by_id[message_id], score)
            for score, message_id in scored
            if message_id in by_id
        ]

    def expand(
        self,
        key: int,
        anchor_id: int,
        *,
        before: int = DEFAULT_CONTEXT_RADIUS,
        after: int = DEFAULT_CONTEXT_RADIUS,
    ) -> list[ConversationMessage]:
        """The anchor message with a little context around it, oldest first.

        Empty when ``anchor_id`` is not one of this profile's own messages (a stale preview id,
        or one belonging to a different profile).
        """

        ensure_assistant_key(key)
        return self.memory_service.list_assistant_messages_around(
            key, anchor_id, before=before, after=after
        )
