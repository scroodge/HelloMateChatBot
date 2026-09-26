"""Repository for owner assistant tasks.

Every state change goes through :meth:`update_where`, a single conditional ``UPDATE`` in its
own short transaction; a read and a write are never combined in one transaction (SQLite in
WAL mode can fail a read transaction that upgrades to a write).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import insert, select, update

from app.database.schema import assistant_tasks
from app.database.util import parse_utc_iso, utc_iso
from app.models.assistant_task import AssistantTask

if TYPE_CHECKING:
    from app.database.db import Database

_TIME_COLUMNS = (
    "due_at",
    "next_check_at",
    "last_notified_at",
    "gave_up_at",
    "lease_until",
    "completed_at",
    "created_at",
    "updated_at",
)


def _encode(value: Any) -> Any:
    return utc_iso(value) if isinstance(value, datetime) else value


def _decode(value: str | None) -> datetime | None:
    return parse_utc_iso(value) if value else None


def _row_to_task(row: Any) -> AssistantTask:
    data = dict(row._mapping)
    for name in _TIME_COLUMNS:
        data[name] = _decode(data[name])
    return AssistantTask(**data)


class AssistantTasksRepository:
    def insert(self, values: Mapping[str, Any], *, now: datetime) -> int:
        raise NotImplementedError

    def get(self, task_id: int) -> AssistantTask | None:
        raise NotImplementedError

    def list_for_owner(
        self, owner_id: int, *, statuses: tuple[str, ...] | None = None
    ) -> list[AssistantTask]:
        raise NotImplementedError

    def update_where(
        self,
        task_id: int,
        expected: Mapping[str, Any],
        values: Mapping[str, Any],
        *,
        now: datetime,
    ) -> int:
        raise NotImplementedError


class AssistantTasksRepositoryImpl(AssistantTasksRepository):
    def __init__(self, db: Database) -> None:
        self._db = db

    def insert(self, values: Mapping[str, Any], *, now: datetime) -> int:
        row = {key: _encode(value) for key, value in values.items()}
        row.setdefault("status", "open")
        row["created_at"] = row["updated_at"] = utc_iso(now)
        with self._db.engine.begin() as conn:
            result = conn.execute(insert(assistant_tasks).values(**row))
            return int(result.inserted_primary_key[0])

    def get(self, task_id: int) -> AssistantTask | None:
        with self._db.engine.connect() as conn:
            row = conn.execute(
                select(assistant_tasks).where(assistant_tasks.c.id == task_id)
            ).fetchone()
        return _row_to_task(row) if row else None

    def list_for_owner(
        self, owner_id: int, *, statuses: tuple[str, ...] | None = None
    ) -> list[AssistantTask]:
        """Return the owner's tasks: dated ones by due time, untimed ones last."""

        query = select(assistant_tasks).where(assistant_tasks.c.owner_id == owner_id)
        if statuses:
            query = query.where(assistant_tasks.c.status.in_(statuses))
        query = query.order_by(
            assistant_tasks.c.due_at.is_(None), assistant_tasks.c.due_at, assistant_tasks.c.id
        )
        with self._db.engine.connect() as conn:
            rows = conn.execute(query).fetchall()
        return [_row_to_task(row) for row in rows]

    def update_where(
        self,
        task_id: int,
        expected: Mapping[str, Any],
        values: Mapping[str, Any],
        *,
        now: datetime,
    ) -> int:
        """Set ``values`` if the row still matches ``expected``; return the matched row count.

        ``expected`` maps column to value (``None`` means ``IS NULL``); datetimes are encoded
        with :func:`utc_iso`. A return value of 0 means the row changed or is gone, and the
        caller must treat that as "already changed".
        """

        conditions = [assistant_tasks.c.id == task_id]
        for column, value in expected.items():
            target = assistant_tasks.c[column]
            conditions.append(target.is_(None) if value is None else target == _encode(value))
        changes = {key: _encode(value) for key, value in values.items()}
        changes["updated_at"] = utc_iso(now)
        with self._db.engine.begin() as conn:
            return conn.execute(
                update(assistant_tasks).where(*conditions).values(**changes)
            ).rowcount
