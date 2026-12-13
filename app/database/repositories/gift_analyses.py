"""Persistence for the per-contact gift analysis cache."""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select, update

from app.database.schema import gift_analyses
from app.database.util import upsert
from app.models.gift import GiftAnalysis

if TYPE_CHECKING:
    from app.database.db import Database


class GiftAnalysesRepositoryImpl:
    """One row per contact; every run replaces the previous cached result."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, user_id: int) -> GiftAnalysis | None:
        with self._db.engine.connect() as connection:
            row = connection.execute(
                select(gift_analyses).where(gift_analyses.c.user_id == user_id)
            ).first()
        return self._from_row(row) if row else None

    def queue(
        self, user_id: int, *, message_count: int, source_message_max_id: int
    ) -> GiftAnalysis:
        now = datetime.now().astimezone().isoformat()
        with self._db.engine.begin() as connection:
            upsert(
                connection,
                gift_analyses,
                {
                    "user_id": user_id,
                    "status": "queued",
                    "result": None,
                    "message_count": message_count,
                    "source_message_max_id": source_message_max_id,
                    "error": None,
                    "created_at": now,
                    "updated_at": now,
                },
                index_elements=["user_id"],
                update_columns=[
                    "status",
                    "result",
                    "message_count",
                    "source_message_max_id",
                    "error",
                    "updated_at",
                ],
            )
        created = self.get(user_id)
        assert created is not None
        return created

    def set_running(self, user_id: int) -> None:
        self._update(user_id, status="running", error=None)

    def complete(
        self,
        user_id: int,
        result: dict[str, Any],
        *,
        message_count: int,
        source_message_max_id: int,
    ) -> None:
        self._update(
            user_id,
            status="ready",
            result=json.dumps(result, ensure_ascii=False),
            message_count=message_count,
            source_message_max_id=source_message_max_id,
            error=None,
        )

    def fail(self, user_id: int, error: str) -> None:
        self._update(user_id, status="failed", error=error)

    def delete(self, user_id: int) -> None:
        with self._db.engine.begin() as connection:
            connection.execute(delete(gift_analyses).where(gift_analyses.c.user_id == user_id))

    def _update(self, user_id: int, **values: Any) -> None:
        """Update an existing row only; a cleared analysis is never resurrected."""
        values["updated_at"] = datetime.now().astimezone().isoformat()
        with self._db.engine.begin() as connection:
            connection.execute(
                update(gift_analyses).where(gift_analyses.c.user_id == user_id).values(**values)
            )

    @staticmethod
    def _from_row(row: object) -> GiftAnalysis:
        raw_result = getattr(row, "result", None)
        return GiftAnalysis(
            user_id=int(row.user_id),
            status=str(row.status),
            result=json.loads(str(raw_result)) if raw_result else None,
            message_count=int(row.message_count),
            source_message_max_id=int(row.source_message_max_id),
            error=str(row.error) if row.error else None,
            created_at=datetime.fromisoformat(str(row.created_at)),
            updated_at=datetime.fromisoformat(str(row.updated_at)),
        )
