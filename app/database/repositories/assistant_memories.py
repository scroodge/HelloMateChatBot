"""Repository for the owner's assistant memories (WI-1.3). Every query is scoped to one owner."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, insert, or_, select, update

from app.database.schema import assistant_memories
from app.database.util import parse_utc_iso, utc_iso
from app.models.assistant_memory import AssistantMemory

if TYPE_CHECKING:
    from app.database.db import Database


def _memory(row) -> AssistantMemory:
    def moment(value: str | None) -> datetime | None:
        return parse_utc_iso(value) if value else None

    return AssistantMemory(
        id=row.id,
        owner_id=row.owner_id,
        profile_id=row.profile_id,
        content=row.content,
        category=row.category,
        permanence=row.permanence,
        source=row.source,
        recall_count=row.recall_count,
        created_at=parse_utc_iso(row.created_at),
        updated_at=parse_utc_iso(row.updated_at),
        last_recalled_at=moment(row.last_recalled_at),
        retired_at=moment(row.retired_at),
        embedding=row.embedding,
        embedding_model=row.embedding_model,
        embedding_dim=row.embedding_dim,
    )


class AssistantMemoriesRepository:
    def insert(
        self,
        *,
        owner_id: int,
        content: str,
        category: str | None,
        permanence: str,
        source: str,
        now: datetime,
        embedding: bytes | None = None,
        embedding_model: str | None = None,
        embedding_dim: int | None = None,
    ) -> int:
        raise NotImplementedError

    def get(self, owner_id: int, memory_id: int) -> AssistantMemory | None:
        raise NotImplementedError

    def list_active(self, owner_id: int, *, limit: int | None = None) -> list[AssistantMemory]:
        raise NotImplementedError

    def count_active(self, owner_id: int, *, permanence: str | None = None) -> int:
        raise NotImplementedError

    def touch_recalled(self, owner_id: int, memory_ids: Sequence[int], now: datetime) -> None:
        raise NotImplementedError

    def promote(
        self, owner_id: int, memory_id: int, *, permanence: str, source: str, now: datetime
    ) -> bool:
        raise NotImplementedError

    def retire(self, owner_id: int, memory_id: int, now: datetime) -> bool:
        raise NotImplementedError

    def delete(self, owner_id: int, memory_id: int) -> bool:
        raise NotImplementedError

    def delete_all_for_owner(self, owner_id: int) -> int:
        raise NotImplementedError

    def list_stale(self, *, target_model: str, after_id: int, limit: int) -> list[AssistantMemory]:
        raise NotImplementedError

    def update_embedding(
        self,
        owner_id: int,
        memory_id: int,
        *,
        embedding: bytes,
        embedding_model: str,
        embedding_dim: int,
    ) -> bool:
        raise NotImplementedError


class AssistantMemoriesRepositoryImpl(AssistantMemoriesRepository):
    def __init__(self, db: Database) -> None:
        self._db = db

    def insert(
        self,
        *,
        owner_id: int,
        content: str,
        category: str | None,
        permanence: str,
        source: str,
        now: datetime,
        embedding: bytes | None = None,
        embedding_model: str | None = None,
        embedding_dim: int | None = None,
    ) -> int:
        stamp = utc_iso(now)
        with self._db.engine.begin() as conn:
            result = conn.execute(
                insert(assistant_memories).values(
                    owner_id=owner_id,
                    content=content,
                    category=category,
                    permanence=permanence,
                    source=source,
                    recall_count=0,
                    created_at=stamp,
                    updated_at=stamp,
                    embedding=embedding,
                    embedding_model=embedding_model,
                    embedding_dim=embedding_dim,
                )
            )
            return int(result.inserted_primary_key[0])

    def get(self, owner_id: int, memory_id: int) -> AssistantMemory | None:
        with self._db.engine.connect() as conn:
            row = conn.execute(
                select(assistant_memories).where(
                    assistant_memories.c.id == memory_id,
                    assistant_memories.c.owner_id == owner_id,
                )
            ).first()
        return _memory(row) if row else None

    def list_active(self, owner_id: int, *, limit: int | None = None) -> list[AssistantMemory]:
        query = (
            select(assistant_memories)
            .where(
                assistant_memories.c.owner_id == owner_id,
                assistant_memories.c.retired_at.is_(None),
            )
            .order_by(assistant_memories.c.id.desc())
        )
        if limit is not None:
            query = query.limit(limit)
        with self._db.engine.connect() as conn:
            return [_memory(row) for row in conn.execute(query).all()]

    def count_active(self, owner_id: int, *, permanence: str | None = None) -> int:
        query = select(func.count()).where(
            assistant_memories.c.owner_id == owner_id,
            assistant_memories.c.retired_at.is_(None),
        )
        if permanence is not None:
            query = query.where(assistant_memories.c.permanence == permanence)
        with self._db.engine.connect() as conn:
            return int(conn.execute(query).scalar_one())

    def touch_recalled(self, owner_id: int, memory_ids: Sequence[int], now: datetime) -> None:
        if not memory_ids:
            return
        with self._db.engine.begin() as conn:
            conn.execute(
                update(assistant_memories)
                .where(
                    assistant_memories.c.owner_id == owner_id,
                    assistant_memories.c.id.in_(list(memory_ids)),
                )
                .values(
                    recall_count=assistant_memories.c.recall_count + 1,
                    last_recalled_at=utc_iso(now),
                )
            )

    def promote(
        self, owner_id: int, memory_id: int, *, permanence: str, source: str, now: datetime
    ) -> bool:
        """Raise permanence and source of an existing row; the content is never touched."""

        with self._db.engine.begin() as conn:
            result = conn.execute(
                update(assistant_memories)
                .where(
                    assistant_memories.c.id == memory_id,
                    assistant_memories.c.owner_id == owner_id,
                    assistant_memories.c.retired_at.is_(None),
                )
                .values(permanence=permanence, source=source, updated_at=utc_iso(now))
            )
        return result.rowcount > 0

    def retire(self, owner_id: int, memory_id: int, now: datetime) -> bool:
        with self._db.engine.begin() as conn:
            result = conn.execute(
                update(assistant_memories)
                .where(
                    assistant_memories.c.id == memory_id,
                    assistant_memories.c.owner_id == owner_id,
                    assistant_memories.c.retired_at.is_(None),
                )
                .values(retired_at=utc_iso(now), updated_at=utc_iso(now))
            )
        return result.rowcount > 0

    def delete(self, owner_id: int, memory_id: int) -> bool:
        with self._db.engine.begin() as conn:
            result = conn.execute(
                delete(assistant_memories).where(
                    assistant_memories.c.id == memory_id,
                    assistant_memories.c.owner_id == owner_id,
                )
            )
        return result.rowcount > 0

    def delete_all_for_owner(self, owner_id: int) -> int:
        with self._db.engine.begin() as conn:
            result = conn.execute(
                delete(assistant_memories).where(assistant_memories.c.owner_id == owner_id)
            )
        return result.rowcount

    def list_stale(self, *, target_model: str, after_id: int, limit: int) -> list[AssistantMemory]:
        """Active memories not yet embedded under ``target_model`` (WI-2.2 re-embed)."""

        query = (
            select(assistant_memories)
            .where(
                assistant_memories.c.retired_at.is_(None),
                assistant_memories.c.id > after_id,
                or_(
                    assistant_memories.c.embedding_model.is_(None),
                    assistant_memories.c.embedding_model != target_model,
                ),
            )
            .order_by(assistant_memories.c.id.asc())
            .limit(limit)
        )
        with self._db.engine.connect() as conn:
            return [_memory(row) for row in conn.execute(query).all()]

    def update_embedding(
        self,
        owner_id: int,
        memory_id: int,
        *,
        embedding: bytes,
        embedding_model: str,
        embedding_dim: int,
    ) -> bool:
        with self._db.engine.begin() as conn:
            result = conn.execute(
                update(assistant_memories)
                .where(
                    assistant_memories.c.id == memory_id,
                    assistant_memories.c.owner_id == owner_id,
                )
                .values(
                    embedding=embedding,
                    embedding_model=embedding_model,
                    embedding_dim=embedding_dim,
                )
            )
        return result.rowcount > 0
