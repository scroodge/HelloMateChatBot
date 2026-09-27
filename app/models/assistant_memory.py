"""Owner memory model for the personal assistant (WI-1.3, ADR 0005)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

PERMANENCE = ("permanent", "transient")
# Higher wins when two memories about the same thing disagree (BORROWED S4). Unknown sources are 0.
SOURCE_PRIORITY = {"user_confirmed": 3, "observed": 2, "auto_captured": 1, "system": 1}
CATEGORIES = ("preference", "person", "routine", "goal", "fact")


@dataclass(frozen=True, slots=True)
class AssistantMemory:
    """One atomic fact about the owner. All datetimes are aware UTC."""

    id: int
    owner_id: int
    content: str
    permanence: str
    source: str
    created_at: datetime
    updated_at: datetime
    category: str | None = None
    profile_id: int | None = None
    recall_count: int = 0
    last_recalled_at: datetime | None = None
    retired_at: datetime | None = None
    embedding: bytes | None = None
    embedding_model: str | None = None
    embedding_dim: int | None = None

    @property
    def priority(self) -> int:
        return SOURCE_PRIORITY.get(self.source, 0)


@dataclass(frozen=True, slots=True)
class RecalledMemory:
    """A memory returned for a query; ``conflicted`` marks the loser of a same-topic conflict."""

    memory: AssistantMemory
    score: float
    similarity: float
    authoritative: bool = True
    conflicted: bool = False
    conflicts_with: tuple[int, ...] = ()
