"""Atomic storage of draft reviews, including the owner's explicit feedback."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from sqlalchemy import delete, insert, select, update

from app.database.schema import feedback_events, owner_reply_pairs, suggestion_outcomes, suggestions
from app.models.owner_reply_pair import OwnerReplyPair

if TYPE_CHECKING:
    from app.database.db import Database

# Pairs created before the inbox was separated from review can still have pending drafts.
REVIEWABLE = ("pending", "awaiting_review")


class OwnerReplyPairsRepository(Protocol):
    def add(
        self, *, suggestion_id: int, user_id: int, owner_message_id: int, owner_reply_text: str
    ) -> OwnerReplyPair | None: ...

    def list_pending(self, limit: int = 50) -> list[OwnerReplyPair]: ...

    def list_reviewable(self, limit: int = 50) -> list[OwnerReplyPair]: ...

    def get(self, pair_id: int) -> OwnerReplyPair | None: ...

    def resolve(
        self,
        pair: OwnerReplyPair,
        status: str,
        reason: str | None = None,
        *,
        outcome: dict | None = None,
    ) -> bool: ...


class OwnerReplyPairsRepositoryImpl(OwnerReplyPairsRepository):
    def __init__(self, db: Database) -> None:
        self._db = db

    def add(
        self, *, suggestion_id: int, user_id: int, owner_message_id: int, owner_reply_text: str
    ) -> OwnerReplyPair | None:
        now = datetime.now().astimezone()
        with self._db.engine.begin() as conn:
            # Claim the draft before inserting the unique pair. Replayed updates and
            # follow-ups can never overwrite the first answer, even on legacy rows.
            claimed = conn.execute(
                update(suggestions)
                .where(
                    suggestions.c.id == suggestion_id,
                    suggestions.c.user_id == user_id,
                    suggestions.c.status == "pending",
                    ~select(owner_reply_pairs.c.id)
                    .where(owner_reply_pairs.c.suggestion_id == suggestion_id)
                    .exists(),
                )
                .values(status="awaiting_review")
            )
            if claimed.rowcount != 1:
                return None
            row = conn.execute(
                insert(owner_reply_pairs)
                .values(
                    suggestion_id=suggestion_id,
                    user_id=user_id,
                    owner_message_id=owner_message_id,
                    owner_reply_text=owner_reply_text,
                    confidence=1.0,
                    status="pending",
                    created_at=now.isoformat(),
                )
                .returning(*owner_reply_pairs.c)
            ).one()
            return self._from_row(row)

    def list_pending(self, limit: int = 50) -> list[OwnerReplyPair]:
        return self._list(limit, include_confirmed=False)

    def list_reviewable(self, limit: int = 50) -> list[OwnerReplyPair]:
        return self._list(limit, include_confirmed=True)

    def _list(self, limit: int, *, include_confirmed: bool) -> list[OwnerReplyPair]:
        visible = (owner_reply_pairs.c.status == "pending") & suggestions.c.status.in_(REVIEWABLE)
        if include_confirmed:
            visible |= (owner_reply_pairs.c.status == "confirmed") & (
                suggestions.c.status == "owner_replied"
            )
        query = (
            select(owner_reply_pairs)
            .join(suggestions, suggestions.c.id == owner_reply_pairs.c.suggestion_id)
            .where(visible, suggestions.c.user_id == owner_reply_pairs.c.user_id)
            .order_by(owner_reply_pairs.c.id.desc())
            .limit(limit)
        )
        with self._db.engine.connect() as conn:
            return [self._from_row(row) for row in conn.execute(query)]

    def get(self, pair_id: int) -> OwnerReplyPair | None:
        with self._db.engine.connect() as conn:
            row = conn.execute(
                select(owner_reply_pairs).where(owner_reply_pairs.c.id == pair_id)
            ).first()
        return self._from_row(row) if row else None

    def resolve(
        self,
        pair: OwnerReplyPair,
        status: str,
        reason: str | None = None,
        *,
        outcome: dict | None = None,
    ) -> bool:
        """Commit a single state transition. A stale button cannot write any of its effects."""
        expected_pair, expected_drafts, next_draft = {
            "confirmed": ("pending", REVIEWABLE, "owner_replied"),
            "rejected": ("pending", REVIEWABLE, "dismissed"),
            "retracted": ("confirmed", ("owner_replied",), "pair_retracted"),
        }[status]
        if (status == "confirmed") != (outcome is not None):
            raise ValueError("Only confirmation requires an outcome")
        sid = pair.suggestion_id
        now = datetime.now().astimezone().isoformat()
        with self._db.engine.begin() as conn:
            draft = conn.execute(
                update(suggestions)
                .where(
                    suggestions.c.id == sid,
                    suggestions.c.user_id == pair.user_id,
                    suggestions.c.status.in_(expected_drafts),
                )
                .values(status=next_draft)
            )
            if draft.rowcount != 1:
                return False
            review = conn.execute(
                update(owner_reply_pairs)
                .where(
                    owner_reply_pairs.c.id == pair.id,
                    owner_reply_pairs.c.suggestion_id == sid,
                    owner_reply_pairs.c.user_id == pair.user_id,
                    owner_reply_pairs.c.status == expected_pair,
                )
                .values(status=status, reason=reason, resolved_at=now)
            )
            if review.rowcount != 1:
                conn.rollback()
                return False
            if status == "retracted":
                conn.execute(
                    delete(suggestion_outcomes).where(suggestion_outcomes.c.suggestion_id == sid)
                )
                conn.execute(
                    delete(feedback_events).where(
                        feedback_events.c.suggestion_id == sid,
                        feedback_events.c.event_type == "owner_replied",
                    )
                )
            else:
                conn.execute(
                    insert(feedback_events).values(
                        suggestion_id=sid, event_type=next_draft, reason=reason, created_at=now
                    )
                )
                if outcome is not None:
                    conn.execute(
                        insert(suggestion_outcomes).values(
                            suggestion_id=sid, created_at=now, **outcome
                        )
                    )
        return True

    @staticmethod
    def _from_row(row: object) -> OwnerReplyPair:
        return OwnerReplyPair(
            id=int(row.id),
            suggestion_id=int(row.suggestion_id),
            user_id=int(row.user_id),
            owner_message_id=int(row.owner_message_id),
            owner_reply_text=row.owner_reply_text,
            confidence=float(row.confidence),
            status=row.status,
            reason=row.reason,
            created_at=datetime.fromisoformat(row.created_at),
            resolved_at=datetime.fromisoformat(row.resolved_at) if row.resolved_at else None,
        )
