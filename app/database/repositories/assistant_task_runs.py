"""Repository for closed task occurrences (WI-3.12)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, insert, select

from app.database.schema import assistant_task_runs
from app.database.util import parse_utc_iso, utc_iso
from app.models.assistant_task_run import AssistantTaskRun

if TYPE_CHECKING:
    from app.database.db import Database


def _row_to_run(row) -> AssistantTaskRun:
    return AssistantTaskRun(
        id=row.id,
        task_id=row.task_id,
        owner_id=row.owner_id,
        due_at=parse_utc_iso(row.due_at),
        status=row.status,
        completed_at=parse_utc_iso(row.completed_at),
        created_at=parse_utc_iso(row.created_at),
    )


class AssistantTaskRunsRepository:
    def add(
        self, *, task_id: int, owner_id: int, due_at: datetime, status: str, completed_at: datetime
    ) -> None:
        raise NotImplementedError

    def list_for_task(
        self, owner_id: int, task_id: int, *, limit: int = 20
    ) -> list[AssistantTaskRun]:
        raise NotImplementedError

    def stats_for_task(self, owner_id: int, task_id: int) -> dict[str, int]:
        raise NotImplementedError

    def list_for_owner(self, owner_id: int, *, limit: int = 5000) -> list[AssistantTaskRun]:
        raise NotImplementedError

    def delete_all_for_owner(self, owner_id: int) -> int:
        raise NotImplementedError

    def delete_older_than(self, cutoff: datetime) -> int:
        raise NotImplementedError


class AssistantTaskRunsRepositoryImpl(AssistantTaskRunsRepository):
    def __init__(self, db: Database) -> None:
        self._db = db

    def add(
        self, *, task_id: int, owner_id: int, due_at: datetime, status: str, completed_at: datetime
    ) -> None:
        with self._db.engine.begin() as conn:
            conn.execute(
                insert(assistant_task_runs).values(
                    task_id=task_id,
                    owner_id=owner_id,
                    due_at=utc_iso(due_at),
                    status=status,
                    completed_at=utc_iso(completed_at),
                    created_at=utc_iso(completed_at),
                )
            )

    def list_for_task(
        self, owner_id: int, task_id: int, *, limit: int = 20
    ) -> list[AssistantTaskRun]:
        with self._db.engine.connect() as conn:
            rows = conn.execute(
                select(assistant_task_runs)
                .where(
                    assistant_task_runs.c.owner_id == owner_id,
                    assistant_task_runs.c.task_id == task_id,
                )
                .order_by(assistant_task_runs.c.id.desc())
                .limit(limit)
            ).all()
        return [_row_to_run(row) for row in rows]

    def stats_for_task(self, owner_id: int, task_id: int) -> dict[str, int]:
        with self._db.engine.connect() as conn:
            rows = conn.execute(
                select(assistant_task_runs.c.status, func.count())
                .where(
                    assistant_task_runs.c.owner_id == owner_id,
                    assistant_task_runs.c.task_id == task_id,
                )
                .group_by(assistant_task_runs.c.status)
            ).all()
        counts = {status: int(count) for status, count in rows}
        return {"done": counts.get("done", 0), "missed": counts.get("missed", 0)}

    def list_for_owner(self, owner_id: int, *, limit: int = 5000) -> list[AssistantTaskRun]:
        with self._db.engine.connect() as conn:
            rows = conn.execute(
                select(assistant_task_runs)
                .where(assistant_task_runs.c.owner_id == owner_id)
                .order_by(assistant_task_runs.c.id.desc())
                .limit(limit)
            ).all()
        return [_row_to_run(row) for row in rows]

    def delete_all_for_owner(self, owner_id: int) -> int:
        with self._db.engine.begin() as conn:
            return conn.execute(
                delete(assistant_task_runs).where(assistant_task_runs.c.owner_id == owner_id)
            ).rowcount

    def delete_older_than(self, cutoff: datetime) -> int:
        """Prune runs older than ``cutoff``, across every owner (the retention job)."""

        with self._db.engine.begin() as conn:
            return conn.execute(
                delete(assistant_task_runs).where(
                    assistant_task_runs.c.created_at < utc_iso(cutoff)
                )
            ).rowcount
