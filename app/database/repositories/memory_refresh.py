"""Persistence for the last known health of the derived memory."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, select

from app.database.schema import memory_refresh_state
from app.database.util import upsert
from app.models.memory import MemoryRefreshState

if TYPE_CHECKING:
    from app.database.db import Database


class MemoryRefreshRepositoryImpl:
    """One row per contact, written on every refresh attempt."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, user_id: int) -> MemoryRefreshState | None:
        with self._db.engine.connect() as connection:
            row = connection.execute(
                select(memory_refresh_state).where(memory_refresh_state.c.user_id == user_id)
            ).first()
        return self._from_row(row) if row is not None else None

    def record_success(
        self,
        user_id: int,
        *,
        at: datetime,
        last_attempt_at: datetime | None = None,
    ) -> None:
        self._write(
            user_id,
            {
                "last_success_at": at.isoformat(),
                "last_attempt_at": (last_attempt_at or at).isoformat(),
                "last_status": "ok",
                "last_error": None,
                "failed_attempts": 0,
                "retry_after": None,
            },
        )

    def record_failure(
        self,
        user_id: int,
        *,
        at: datetime,
        error: str,
        failed_attempts: int,
        retry_after: datetime,
        last_success_at: datetime | None = None,
    ) -> None:
        self._write(
            user_id,
            {
                "last_success_at": last_success_at.isoformat() if last_success_at else None,
                "last_attempt_at": at.isoformat(),
                "last_status": "failed",
                "last_error": error[:500],
                "failed_attempts": failed_attempts,
                "retry_after": retry_after.isoformat(),
            },
        )

    def delete(self, user_id: int) -> None:
        with self._db.engine.begin() as connection:
            connection.execute(
                delete(memory_refresh_state).where(memory_refresh_state.c.user_id == user_id)
            )

    def _write(self, user_id: int, values: dict[str, object]) -> None:
        with self._db.engine.begin() as connection:
            upsert(
                connection,
                memory_refresh_state,
                {"user_id": user_id, **values},
                index_elements=["user_id"],
                update_columns=list(values),
            )

    @staticmethod
    def _from_row(row: object) -> MemoryRefreshState:
        return MemoryRefreshState(
            user_id=int(row.user_id),
            last_success_at=_parse(row.last_success_at),
            last_attempt_at=_parse(row.last_attempt_at),
            last_status=str(row.last_status or "ok"),
            last_error=str(row.last_error) if row.last_error else None,
            failed_attempts=int(row.failed_attempts or 0),
            retry_after=_parse(row.retry_after),
        )


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None
