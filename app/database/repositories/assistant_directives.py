"""Repository for standing instructions of one assistant profile (WI-3.7)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, insert, select

from app.database.schema import assistant_directives
from app.database.util import parse_utc_iso, utc_iso
from app.models.assistant_directive import AssistantDirective

if TYPE_CHECKING:
    from app.database.db import Database


def _directive(row) -> AssistantDirective:
    return AssistantDirective(
        id=row.id,
        owner_id=row.owner_id,
        profile_id=row.profile_id,
        content=row.content,
        priority=row.priority,
        created_at=parse_utc_iso(row.created_at),
        updated_at=parse_utc_iso(row.updated_at),
    )


class AssistantDirectivesRepository:
    def insert(
        self, *, owner_id: int, profile_id: int, content: str, priority: int, now: datetime
    ) -> int:
        raise NotImplementedError

    def get(self, owner_id: int, directive_id: int) -> AssistantDirective | None:
        raise NotImplementedError

    def list_for_profile(self, owner_id: int, profile_id: int) -> list[AssistantDirective]:
        raise NotImplementedError

    def count_for_profile(self, owner_id: int, profile_id: int) -> int:
        raise NotImplementedError

    def delete(self, owner_id: int, directive_id: int) -> bool:
        raise NotImplementedError

    def delete_for_owner(self, owner_id: int) -> int:
        raise NotImplementedError


class AssistantDirectivesRepositoryImpl(AssistantDirectivesRepository):
    def __init__(self, db: Database) -> None:
        self._db = db

    def insert(
        self, *, owner_id: int, profile_id: int, content: str, priority: int, now: datetime
    ) -> int:
        stamp = utc_iso(now)
        with self._db.engine.begin() as conn:
            result = conn.execute(
                insert(assistant_directives).values(
                    owner_id=owner_id,
                    profile_id=profile_id,
                    content=content,
                    priority=priority,
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
            return int(result.inserted_primary_key[0])

    def get(self, owner_id: int, directive_id: int) -> AssistantDirective | None:
        with self._db.engine.connect() as conn:
            row = conn.execute(
                select(assistant_directives).where(
                    assistant_directives.c.id == directive_id,
                    assistant_directives.c.owner_id == owner_id,
                )
            ).first()
        return _directive(row) if row else None

    def list_for_profile(self, owner_id: int, profile_id: int) -> list[AssistantDirective]:
        query = (
            select(assistant_directives)
            .where(
                assistant_directives.c.owner_id == owner_id,
                assistant_directives.c.profile_id == profile_id,
            )
            .order_by(assistant_directives.c.priority.desc(), assistant_directives.c.id)
        )
        with self._db.engine.connect() as conn:
            return [_directive(row) for row in conn.execute(query).all()]

    def count_for_profile(self, owner_id: int, profile_id: int) -> int:
        with self._db.engine.connect() as conn:
            return int(
                conn.execute(
                    select(func.count()).where(
                        assistant_directives.c.owner_id == owner_id,
                        assistant_directives.c.profile_id == profile_id,
                    )
                ).scalar_one()
            )

    def delete(self, owner_id: int, directive_id: int) -> bool:
        with self._db.engine.begin() as conn:
            result = conn.execute(
                delete(assistant_directives).where(
                    assistant_directives.c.id == directive_id,
                    assistant_directives.c.owner_id == owner_id,
                )
            )
        return result.rowcount > 0

    def delete_for_owner(self, owner_id: int) -> int:
        with self._db.engine.begin() as conn:
            result = conn.execute(
                delete(assistant_directives).where(assistant_directives.c.owner_id == owner_id)
            )
        return result.rowcount
