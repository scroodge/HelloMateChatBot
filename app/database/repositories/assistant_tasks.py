"""Repository for owner assistant tasks.

Every state change goes through :meth:`update_where`, a single conditional ``UPDATE`` in its
own short transaction; a read and a write are never combined in one transaction (SQLite in
WAL mode can fail a read transaction that upgrades to a write).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, insert, or_, select, update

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

    def select_due(self, owner_id: int, now: datetime, *, limit: int = 100) -> list[AssistantTask]:
        raise NotImplementedError

    def owners_with_due(self, now: datetime) -> list[int]:
        raise NotImplementedError

    def try_lease(
        self,
        task_id: int,
        seen_next_check_at: datetime,
        now: datetime,
        lease_until: datetime,
        token: str,
    ) -> int:
        raise NotImplementedError

    def defer_many(self, task_ids: list[int], until: datetime, now: datetime) -> int:
        raise NotImplementedError

    def clear_expired_leases(self, owner_id: int, now: datetime) -> int:
        raise NotImplementedError

    def delete_all_for_owner(self, owner_id: int) -> int:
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

    # -- scheduling (docs/assistant/ARCHITECTURE.md section 5.2) -------------------------------

    @staticmethod
    def _selectable(now: datetime):
        """The one selection rule: open, scheduled, due, and not held by a live lease."""

        return (
            assistant_tasks.c.status == "open",
            assistant_tasks.c.next_check_at.is_not(None),
            assistant_tasks.c.next_check_at <= utc_iso(now),
            or_(
                assistant_tasks.c.lease_until.is_(None),
                assistant_tasks.c.lease_until <= utc_iso(now),
            ),
        )

    def select_due(self, owner_id: int, now: datetime, *, limit: int = 100) -> list[AssistantTask]:
        with self._db.engine.connect() as conn:
            rows = conn.execute(
                select(assistant_tasks)
                .where(assistant_tasks.c.owner_id == owner_id, *self._selectable(now))
                .order_by(assistant_tasks.c.next_check_at, assistant_tasks.c.id)
                .limit(limit)
            ).fetchall()
        return [_row_to_task(row) for row in rows]

    def owners_with_due(self, now: datetime) -> list[int]:
        with self._db.engine.connect() as conn:
            rows = conn.execute(
                select(assistant_tasks.c.owner_id).where(*self._selectable(now)).distinct()
            ).fetchall()
        return [int(row.owner_id) for row in rows]

    def try_lease(
        self,
        task_id: int,
        seen_next_check_at: datetime,
        now: datetime,
        lease_until: datetime,
        token: str,
    ) -> int:
        """Take the task for one send. Matches 0 rows when it changed or is already leased."""

        with self._db.engine.begin() as conn:
            return conn.execute(
                update(assistant_tasks)
                .where(
                    assistant_tasks.c.id == task_id,
                    assistant_tasks.c.status == "open",
                    assistant_tasks.c.next_check_at == utc_iso(seen_next_check_at),
                    or_(
                        assistant_tasks.c.lease_until.is_(None),
                        assistant_tasks.c.lease_until <= utc_iso(now),
                    ),
                )
                .values(
                    lease_until=utc_iso(lease_until),
                    lease_token=token,
                    updated_at=utc_iso(now),
                )
            ).rowcount

    def defer_many(self, task_ids: list[int], until: datetime, now: datetime) -> int:
        """Move ``next_check_at`` of due, unleased open tasks to ``until`` in one statement."""

        if not task_ids:
            return 0
        with self._db.engine.begin() as conn:
            return conn.execute(
                update(assistant_tasks)
                .where(assistant_tasks.c.id.in_(task_ids), *self._selectable(now))
                .values(next_check_at=utc_iso(until), updated_at=utc_iso(now))
            ).rowcount

    def clear_expired_leases(self, owner_id: int, now: datetime) -> int:
        """Tidy up leases that ran out (selection already ignores them). Returns the count."""

        with self._db.engine.begin() as conn:
            return conn.execute(
                update(assistant_tasks)
                .where(
                    assistant_tasks.c.owner_id == owner_id,
                    assistant_tasks.c.lease_until.is_not(None),
                    assistant_tasks.c.lease_until <= utc_iso(now),
                )
                .values(lease_until=None, lease_token=None)
            ).rowcount

    def delete_all_for_owner(self, owner_id: int) -> int:
        """Every task of this owner, regardless of status (WI-3.10 wipe)."""

        with self._db.engine.begin() as conn:
            return conn.execute(
                delete(assistant_tasks).where(assistant_tasks.c.owner_id == owner_id)
            ).rowcount
