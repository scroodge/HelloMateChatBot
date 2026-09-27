"""Durable memory of the owner for the personal assistant (WI-1.3, ADR 0005).

Rules borrowed from BORROWED_SOLUTIONS S1-S7:

- writes are append-only: a new fact never overwrites another; a duplicate (cosine similarity
  >= ``dedup_threshold`` inside the same category) is skipped, except that an explicit
  "remember" of an already stored fact raises its permanence and source (the content stays);
- conflicts are resolved when memory is *read*: two facts of one category that are both close to
  the query but differ are ranked by source priority, then recency; the loser is flagged so the
  context marks it "may be outdated";
- ranking is ``similarity + log2(recall_count + 1) * weight``;
- transient facts are capped; the ones recalled least (with a lazy decay by time since last
  touch) and then the oldest go first; permanent facts are never evicted.

Secrets are refused here too, so neither an explicit request nor a model can store them. Every
embedding remembers the model that made it. If the embedding model is unreachable, writes still
succeed (dedup falls back to an exact text match) and recall falls back to the newest permanent
facts, so a model outage never blocks a reply.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.models.assistant_memory import (
    SOURCE_PRIORITY,
    AssistantMemory,
    RecalledMemory,
)
from app.services.assistant_memory_rules import looks_secret
from app.services.assistant_settings import AssistantSettings, Clock, SystemClock
from app.services.embedding_service import batch_cosine_similarity, cosine_similarity

logger = logging.getLogger(__name__)

MAX_CONTENT_CHARS = 300
DEDUP_THRESHOLD = 0.85
CONFLICT_QUERY_SIMILARITY = 0.5
MIN_RECALL_SIMILARITY = 0.35
RECALL_WEIGHT = 0.02
DECAY_PER_HOUR = 0.02
DEFAULT_RECALL_LIMIT = 5
CONFLICT_MARK = " (may be outdated)"

_PERMANENCE_RANK = {"transient": 0, "permanent": 1}


@dataclass(frozen=True, slots=True)
class RememberResult:
    """``status``: stored | duplicate | promoted | empty | too_long | secret."""

    status: str
    memory: AssistantMemory | None = None

    @property
    def stored(self) -> bool:
        return self.status == "stored"


def _normalize(text: str) -> str:
    return " ".join(text.split())


def _same_text(left: str, right: str) -> bool:
    return _normalize(left).casefold() == _normalize(right).casefold()


class AssistantMemoryService:
    def __init__(
        self,
        *,
        repository: Any,
        embedding_service: Any | None,
        settings: AssistantSettings,
        clock: Clock | None = None,
        dedup_threshold: float = DEDUP_THRESHOLD,
        min_similarity: float = MIN_RECALL_SIMILARITY,
        recall_weight: float = RECALL_WEIGHT,
        decay_per_hour: float = DECAY_PER_HOUR,
    ) -> None:
        self.repository = repository
        self.embedding_service = embedding_service
        self.settings = settings
        self.clock = clock or SystemClock()
        self.dedup_threshold = dedup_threshold
        self.min_similarity = min_similarity
        self.recall_weight = recall_weight
        self.decay_per_hour = decay_per_hour

    # ------------------------------------------------------------------
    # embeddings
    # ------------------------------------------------------------------

    @property
    def embedding_model(self) -> str | None:
        return getattr(self.embedding_service, "model", None) if self.embedding_service else None

    async def _embed(self, text: str) -> bytes | None:
        if self.embedding_service is None:
            return None
        try:
            return await self.embedding_service.embed(text)
        except Exception:
            logger.warning("Assistant memory: the embedding model is unavailable", exc_info=True)
            return None

    def _comparable(self, memory: AssistantMemory, vector: bytes | None) -> bool:
        return (
            vector is not None
            and memory.embedding is not None
            and memory.embedding_model == self.embedding_model
            and memory.embedding_dim == len(vector) // 4
        )

    # ------------------------------------------------------------------
    # writes
    # ------------------------------------------------------------------

    async def remember(
        self,
        owner_id: int,
        content: str,
        *,
        source: str,
        permanence: str = "transient",
        category: str | None = None,
    ) -> RememberResult:
        text = _normalize(content)
        if not text:
            return RememberResult("empty")
        if looks_secret(text):
            return RememberResult("secret")
        if len(text) > MAX_CONTENT_CHARS:
            return RememberResult("too_long")

        vector = await self._embed(text)
        duplicate = self._find_duplicate(owner_id, text, category, vector)
        if duplicate is not None:
            return self._merge_duplicate(owner_id, duplicate, source, permanence)

        now = self.clock.now()
        memory_id = self.repository.insert(
            owner_id=owner_id,
            content=text,
            category=category,
            permanence=permanence,
            source=source,
            now=now,
            embedding=vector,
            embedding_model=self.embedding_model if vector is not None else None,
            embedding_dim=len(vector) // 4 if vector is not None else None,
        )
        if permanence == "transient":
            self._enforce_cap(owner_id, keep=memory_id, now=now)
        return RememberResult("stored", self.repository.get(owner_id, memory_id))

    def _find_duplicate(
        self, owner_id: int, text: str, category: str | None, vector: bytes | None
    ) -> AssistantMemory | None:
        best: tuple[float, AssistantMemory] | None = None
        for existing in self.repository.list_active(owner_id):
            # A write without a category (an explicit "remember") matches a fact of any category.
            if category is not None and existing.category != category:
                continue
            if _same_text(existing.content, text):
                return existing
            if self._comparable(existing, vector):
                score = cosine_similarity(vector, existing.embedding)
                if score >= self.dedup_threshold and (best is None or score > best[0]):
                    best = (score, existing)
        return best[1] if best else None

    def _merge_duplicate(
        self, owner_id: int, existing: AssistantMemory, source: str, permanence: str
    ) -> RememberResult:
        """Append-only: the text stays; a stronger source or permanence may be raised."""

        stronger_source = SOURCE_PRIORITY.get(source, 0) > existing.priority
        longer_lived = _PERMANENCE_RANK[permanence] > _PERMANENCE_RANK[existing.permanence]
        if not (stronger_source or longer_lived):
            return RememberResult("duplicate", existing)
        self.repository.promote(
            owner_id,
            existing.id,
            permanence=permanence if longer_lived else existing.permanence,
            source=source if stronger_source else existing.source,
            now=self.clock.now(),
        )
        return RememberResult("promoted", self.repository.get(owner_id, existing.id))

    def _effective_recall(self, memory: AssistantMemory, now: datetime) -> float:
        touched = memory.last_recalled_at or memory.updated_at
        hours = max(0.0, (now - touched).total_seconds() / 3600)
        return memory.recall_count - hours * self.decay_per_hour

    def _enforce_cap(self, owner_id: int, *, keep: int, now: datetime) -> None:
        cap = self.settings.get_int("assistant_memory_max_transient", owner_id)
        active = self.repository.list_active(owner_id)
        transient = [m for m in active if m.permanence == "transient"]
        excess = len(transient) - cap
        if excess <= 0:
            return
        victims = sorted(
            (m for m in transient if m.id != keep),
            key=lambda m: (self._effective_recall(m, now), m.created_at, m.id),
        )
        for victim in victims[:excess]:
            self.repository.delete(owner_id, victim.id)

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------

    async def recall(
        self, owner_id: int, query: str, limit: int = DEFAULT_RECALL_LIMIT
    ) -> list[RecalledMemory]:
        """The memories relevant to ``query``, best first. Never raises for a model outage."""

        memories = self.repository.list_active(owner_id)
        if not memories:
            return []
        vector = await self._embed(_normalize(query)) if query.strip() else None
        if vector is None:
            return self._fallback(memories, limit)

        comparable = [m for m in memories if self._comparable(m, vector)]
        # Vectorized (WI-2.6): one batched numpy pass instead of a per-pair Python loop, run off
        # the event loop so a large memory set never blocks a chat reply in flight.
        similarities = await asyncio.to_thread(
            batch_cosine_similarity, vector, [m.embedding for m in comparable]
        )
        scored: list[tuple[float, float, AssistantMemory]] = []
        for memory, similarity in zip(comparable, similarities, strict=True):
            if similarity < self.min_similarity:
                continue
            boost = math.log2(memory.recall_count + 1) * self.recall_weight
            scored.append((similarity + boost, similarity, memory))
        scored.sort(key=lambda item: (-item[0], -item[2].id))
        recalled = self._resolve_conflicts(scored[:limit])
        self.repository.touch_recalled(owner_id, [r.memory.id for r in recalled], self.clock.now())
        return recalled

    @staticmethod
    def _fallback(memories: list[AssistantMemory], limit: int) -> list[RecalledMemory]:
        """No usable query vector: the newest permanent facts, so the assistant still knows them."""

        permanent = [m for m in memories if m.permanence == "permanent"][:limit]
        return [RecalledMemory(m, score=0.0, similarity=0.0) for m in permanent]

    @staticmethod
    def _resolve_conflicts(
        scored: list[tuple[float, float, AssistantMemory]],
    ) -> list[RecalledMemory]:
        """Same category, both close to the query, different text: source priority, then recency."""

        losers: dict[int, set[int]] = {}
        winners: dict[int, set[int]] = {}
        for i, (_, sim_a, a) in enumerate(scored):
            for _, sim_b, b in scored[i + 1 :]:
                if a.category is None or a.category != b.category:
                    continue
                if min(sim_a, sim_b) <= CONFLICT_QUERY_SIMILARITY or _same_text(
                    a.content, b.content
                ):
                    continue
                a_wins = (a.priority, a.updated_at, a.id) >= (b.priority, b.updated_at, b.id)
                winner, loser = (a, b) if a_wins else (b, a)
                losers.setdefault(loser.id, set()).add(winner.id)
                winners.setdefault(winner.id, set()).add(loser.id)
        results = []
        for score, similarity, memory in scored:
            conflicted = memory.id in losers
            partners = losers.get(memory.id) or winners.get(memory.id) or set()
            results.append(
                RecalledMemory(
                    memory,
                    score=score,
                    similarity=similarity,
                    authoritative=not conflicted,
                    conflicted=conflicted,
                    conflicts_with=tuple(sorted(partners)),
                )
            )
        return results

    @staticmethod
    def context_lines(recalled: list[RecalledMemory]) -> list[str]:
        """The facts for the context compiler; a conflicted one is marked as possibly outdated."""

        return [r.memory.content + (CONFLICT_MARK if r.conflicted else "") for r in recalled]

    # ------------------------------------------------------------------
    # owner management
    # ------------------------------------------------------------------

    def list_memories(self, owner_id: int, limit: int = 50) -> list[AssistantMemory]:
        return self.repository.list_active(owner_id, limit=limit)

    def get(self, owner_id: int, memory_id: int) -> AssistantMemory | None:
        memory = self.repository.get(owner_id, memory_id)
        return memory if memory is not None and memory.retired_at is None else None

    def forget(self, owner_id: int, memory_id: int) -> bool:
        """Delete for real: the owner asked for it to go, so the text and vector are removed."""

        return bool(self.repository.delete(owner_id, memory_id))

    def forget_all(self, owner_id: int) -> int:
        """Every memory of this owner, active or retired (WI-3.10 wipe)."""

        return self.repository.delete_all_for_owner(owner_id)
