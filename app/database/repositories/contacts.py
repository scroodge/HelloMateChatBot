"""First-seen metadata and explicit owner approval, shared by both event loops."""

from __future__ import annotations

from datetime import UTC, datetime
from threading import RLock
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import delete, select, union, update

from app.database import schema as s
from app.database.schema import contact_access as contacts
from app.database.util import utc_iso

if TYPE_CHECKING:
    from app.database.db import Database


# Everything that belongs to one contact's conversation and derived learning.
# ``business_chats`` is keyed by ``contact_user_id`` and is handled separately.
CONTACT_DATA_TABLES = (
    s.conversation_message_embeddings,
    s.recall_index_meta,
    s.conversation_summaries,
    s.contact_facts_meta,
    s.contact_facts,
    s.contact_fact_history,
    s.contact_examples,
    s.contact_style_profiles,
    s.mood_entries,
    s.reply_decisions,
    s.suggestions,
    s.shadow_reviews,
    s.owner_reply_pairs,
    s.learning_proposals,
    s.user_greetings,
    s.user_greeting_rules,
    s.user_settings,
    s.user_profiles,
    s.gift_analyses,
    s.memory_refresh_state,
    s.conversation_messages,
)


class ContactRepository:
    def __init__(self, db: Database) -> None:
        self.db = db
        # The bot and API share this repository. Only hold across synchronous work.
        self.lock = RLock()

    def discover(self, user_id: int, name: str | None, source: str) -> None:
        with self.lock, self.db.engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                from sqlalchemy.dialects.postgresql import insert
            else:
                from sqlalchemy.dialects.sqlite import insert

            stmt = insert(contacts).values(
                user_id=user_id,
                display_name=name,
                source=source,
                discovered_at=utc_iso(datetime.now(UTC)),
            )
            # Never infer the first source from a subsequent message.
            if name:
                stmt = stmt.on_conflict_do_update(
                    index_elements=["user_id"],
                    set_={"display_name": name},
                    where=contacts.c.display_name.is_(None),
                )
            else:
                stmt = stmt.on_conflict_do_nothing(index_elements=["user_id"])
            conn.execute(stmt)

    def import_existing(self, *, include_history: bool = True) -> None:
        """Cover unversioned databases and settings created outside the Telegram pipeline."""
        sources = [
            select(s.user_profiles.c.user_id),
            select(s.user_settings.c.user_id),
        ]
        if include_history:
            sources.append(select(s.business_chats.c.contact_user_id))
            sources.append(select(s.conversation_messages.c.user_id))
        ids = union(*sources).subquery()
        missing = (
            select(ids.c.user_id, s.user_profiles.c.display_name)
            .outerjoin(s.user_profiles, s.user_profiles.c.user_id == ids.c.user_id)
            .outerjoin(contacts, contacts.c.user_id == ids.c.user_id)
            .where(ids.c.user_id > 0, contacts.c.user_id.is_(None))
        )
        with self.lock, self.db.engine.begin() as conn:
            conn.execute(contacts.insert().from_select(["user_id", "display_name"], missing))

    def list_contacts(self, approved: bool) -> list[dict]:
        query = select(
            contacts.c.user_id, contacts.c.display_name, contacts.c.source, contacts.c.discovered_at
        ).where(
            contacts.c.approval_id.is_not(None) if approved else contacts.c.approval_id.is_(None)
        )
        with self.db.engine.connect() as conn:
            rows = conn.execute(query.order_by(contacts.c.discovered_at.desc(), contacts.c.user_id))
            return [dict(row) for row in rows.mappings()]

    def approval(self, user_id: int) -> str | None:
        with self.db.engine.connect() as conn:
            return conn.scalar(select(contacts.c.approval_id).where(contacts.c.user_id == user_id))

    def set_approval(self, user_id: int, owner_id: int | None) -> bool:
        with self.lock, self.db.engine.begin() as conn:
            target = contacts.c.user_id == user_id
            if conn.scalar(select(contacts.c.user_id).where(target)) is None:
                return False
            if owner_id is not None:
                conn.execute(
                    update(contacts)
                    .where(target, contacts.c.approval_id.is_(None))
                    .values(approval_id=uuid4().hex, approved_by=owner_id)
                )
            else:
                conn.execute(
                    update(contacts).where(target).values(approval_id=None, approved_by=None)
                )
                self._retire_pending(conn, user_id)
            return True

    @staticmethod
    def _retire_pending(conn, user_id: int) -> None:
        conn.execute(
            update(s.suggestions)
            .where(
                s.suggestions.c.user_id == user_id,
                s.suggestions.c.status.in_(("pending", "awaiting_review")),
            )
            .values(status="superseded")
        )
        conn.execute(
            update(s.shadow_reviews)
            .where(s.shadow_reviews.c.user_id == user_id, s.shadow_reviews.c.status == "queued")
            .values(status="cancelled")
        )

    def clear_history(self, user_id: int) -> bool:
        with self.lock, self.db.engine.begin() as conn:
            target = contacts.c.user_id == user_id
            if conn.scalar(select(contacts.c.user_id).where(target)) is None:
                return False
            # Invalidate callbacks that have already read the old conversation.
            conn.execute(
                update(contacts)
                .where(target, contacts.c.approval_id.is_not(None))
                .values(approval_id=uuid4().hex)
            )
            self._retire_pending(conn, user_id)
            for table in (
                s.conversation_message_embeddings,
                s.recall_index_meta,
                s.conversation_summaries,
                s.contact_facts_meta,
                s.memory_refresh_state,
                s.conversation_messages,
            ):
                conn.execute(delete(table).where(table.c.user_id == user_id))
            return True

    def delete_contact(self, user_id: int) -> bool:
        """Remove the contact and everything derived from their conversation.

        Operational traces without message text (``generation_runs``, ``events``) stay:
        they feed token accounting and carry no conversation content.
        """

        with self.lock, self.db.engine.begin() as conn:
            target = contacts.c.user_id == user_id
            if conn.scalar(select(contacts.c.user_id).where(target)) is None:
                return False
            self._retire_pending(conn, user_id)
            for table in CONTACT_DATA_TABLES:
                conn.execute(delete(table).where(table.c.user_id == user_id))
            conn.execute(
                delete(s.business_chats).where(s.business_chats.c.contact_user_id == user_id)
            )
            conn.execute(delete(contacts).where(target))
            return True
