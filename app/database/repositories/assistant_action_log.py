"""Repository for the assistant action log (executed sends, deferrals, suppressions, failures)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, insert, select

from app.database.schema import assistant_action_log
from app.database.util import parse_utc_iso, utc_iso

if TYPE_CHECKING:
    from app.database.db import Database


@dataclass(frozen=True, slots=True)
class ActionLogEntry:
    id: int
    owner_id: int
    run_id: str
    kind: str
    action_type: str
    outcome: str
    created_at: datetime
    task_id: int | None = None
    payload: dict[str, Any] | None = None
    rationale: str | None = None
    error: str | None = None


class AssistantActionLogRepository:
    def add(
        self,
        *,
        owner_id: int,
        run_id: str,
        kind: str,
        action_type: str,
        outcome: str,
        now: datetime,
        task_id: int | None = None,
        payload: dict[str, Any] | None = None,
        rationale: str | None = None,
        error: str | None = None,
    ) -> None:
        raise NotImplementedError

    def count_executed(self, owner_id: int, action_type: str, since: datetime) -> int:
        raise NotImplementedError

    def list_for_owner(
        self, owner_id: int, *, limit: int = 50, offset: int = 0
    ) -> list[ActionLogEntry]:
        raise NotImplementedError

    def delete_for_owner(self, owner_id: int) -> int:
        raise NotImplementedError

    def delete_older_than(self, cutoff: datetime) -> int:
        raise NotImplementedError


class AssistantActionLogRepositoryImpl(AssistantActionLogRepository):
    def __init__(self, db: Database) -> None:
        self._db = db

    def add(
        self,
        *,
        owner_id: int,
        run_id: str,
        kind: str,
        action_type: str,
        outcome: str,
        now: datetime,
        task_id: int | None = None,
        payload: dict[str, Any] | None = None,
        rationale: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._db.engine.begin() as conn:
            conn.execute(
                insert(assistant_action_log).values(
                    owner_id=owner_id,
                    run_id=run_id,
                    kind=kind,
                    task_id=task_id,
                    action_type=action_type,
                    payload=json.dumps(payload, ensure_ascii=False) if payload else None,
                    rationale=rationale,
                    outcome=outcome,
                    error=error,
                    created_at=utc_iso(now),
                )
            )

    def count_executed(self, owner_id: int, action_type: str, since: datetime) -> int:
        with self._db.engine.connect() as conn:
            return int(
                conn.execute(
                    select(func.count()).where(
                        assistant_action_log.c.owner_id == owner_id,
                        assistant_action_log.c.action_type == action_type,
                        assistant_action_log.c.outcome == "executed",
                        assistant_action_log.c.created_at >= utc_iso(since),
                    )
                ).scalar_one()
            )

    def list_for_owner(
        self, owner_id: int, *, limit: int = 50, offset: int = 0
    ) -> list[ActionLogEntry]:
        with self._db.engine.connect() as conn:
            rows = conn.execute(
                select(assistant_action_log)
                .where(assistant_action_log.c.owner_id == owner_id)
                .order_by(assistant_action_log.c.id.desc())
                .limit(limit)
                .offset(offset)
            ).all()
        return [
            ActionLogEntry(
                id=row.id,
                owner_id=row.owner_id,
                run_id=row.run_id,
                kind=row.kind,
                action_type=row.action_type,
                outcome=row.outcome,
                created_at=parse_utc_iso(row.created_at),
                task_id=row.task_id,
                payload=json.loads(row.payload) if row.payload else None,
                rationale=row.rationale,
                error=row.error,
            )
            for row in rows
        ]

    def delete_for_owner(self, owner_id: int) -> int:
        with self._db.engine.begin() as conn:
            return conn.execute(
                delete(assistant_action_log).where(assistant_action_log.c.owner_id == owner_id)
            ).rowcount

    def delete_older_than(self, cutoff: datetime) -> int:
        """Prune entries older than ``cutoff``, across every owner (the retention job)."""

        with self._db.engine.begin() as conn:
            return conn.execute(
                delete(assistant_action_log).where(
                    assistant_action_log.c.created_at < utc_iso(cutoff)
                )
            ).rowcount
