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
    """One row per contact; every run replaces the result but keeps the signals.

    ``signals`` and ``signals_max_id`` let a later run read only the messages that
    arrived since, instead of re-reading the whole history.
    """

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

    def store_signals(
        self,
        user_id: int,
        signals: dict[str, list[dict[str, object]]],
        *,
        signals_max_id: int,
    ) -> None:
        """Persist merged signals before synthesis so a failed run keeps its work."""

        self._update(
            user_id,
            signals=json.dumps(signals, ensure_ascii=False),
            signals_max_id=signals_max_id,
        )

    def complete(
        self,
        user_id: int,
        result: dict[str, Any],
        *,
        message_count: int,
        source_message_max_id: int,
        signals: dict[str, list[dict[str, object]]] | None = None,
        signals_max_id: int | None = None,
    ) -> None:
        values: dict[str, Any] = {
            "status": "ready",
            "result": json.dumps(result, ensure_ascii=False),
            "message_count": message_count,
            "source_message_max_id": source_message_max_id,
            "error": None,
        }
        if signals is not None:
            values["signals"] = json.dumps(signals, ensure_ascii=False)
        if signals_max_id is not None:
            values["signals_max_id"] = signals_max_id
        self._update(user_id, **values)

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
        raw_signals = getattr(row, "signals", None)
        return GiftAnalysis(
            user_id=int(row.user_id),
            status=str(row.status),
            result=json.loads(str(raw_result)) if raw_result else None,
            message_count=int(row.message_count),
            source_message_max_id=int(row.source_message_max_id),
            signals=json.loads(str(raw_signals)) if raw_signals else None,
            signals_max_id=int(getattr(row, "signals_max_id", 0) or 0),
            error=str(row.error) if row.error else None,
            created_at=datetime.fromisoformat(str(row.created_at)),
            updated_at=datetime.fromisoformat(str(row.updated_at)),
        )
