"""Conversation memory business logic."""

from __future__ import annotations

from datetime import datetime

from app.database.repositories.memory import MemoryRepository
from app.models.memory import (
    ContactStyleProfile,
    ConversationMessage,
    ConversationSummary,
    OwnerStyleProfile,
)
from app.services.assistant_scope import ensure_assistant_key, ensure_contact_key


class MemoryService:
    """Store and retrieve conversation history."""

    def __init__(self, repository: MemoryRepository, window_size: int = 20) -> None:
        self.repository = repository
        self.window_size = window_size

    def record_user_message(
        self,
        user_id: int,
        content: str,
        now: datetime | None = None,
    ) -> ConversationMessage:
        """Persist a contact (incoming) message."""

        return self._record_message(user_id, "user", content, now, authored_by="contact")

    def record_assistant_message(
        self,
        user_id: int,
        content: str,
        now: datetime | None = None,
        authored_by: str = "bot",
    ) -> ConversationMessage:
        """Persist an assistant-side message.

        ``authored_by`` distinguishes a real owner reply ("owner", typed by the
        human in suggest/off mode) from an AI-generated one ("bot"). Only owner
        replies feed the style-learning profile.
        """

        return self._record_message(user_id, "assistant", content, now, authored_by=authored_by)

    def _record_message(
        self,
        user_id: int,
        role: str,
        content: str,
        now: datetime | None,
        authored_by: str | None = None,
    ) -> ConversationMessage:
        message = ConversationMessage(
            user_id=user_id,
            role=role,
            content=content,
            created_at=now or datetime.now().astimezone(),
            authored_by=authored_by,
        )
        return self.repository.add_message(message)

    def recent_messages(self, user_id: int) -> list[ConversationMessage]:
        """Return the latest message window for a user."""

        return self.repository.list_messages(user_id, limit=self.window_size)

    def get_summary(self, user_id: int) -> ConversationSummary | None:
        """Return a stored conversation summary."""

        return self.repository.get_summary(user_id)

    def set_summary(
        self,
        user_id: int,
        summary: str,
        covered_count: int = 0,
        now: datetime | None = None,
    ) -> ConversationSummary:
        """Persist a conversation summary and how many oldest messages it covers."""

        ensure_contact_key(user_id)
        item = ConversationSummary(
            user_id=user_id,
            summary=summary,
            updated_at=now or datetime.now().astimezone(),
            covered_count=covered_count,
        )
        return self.repository.set_summary(item)

    def delete_summary(self, user_id: int) -> None:
        """Delete only the derived summary while preserving chat messages."""

        self.repository.delete_summary(user_id)

    def clear_messages(self, user_id: int) -> None:
        """Delete all conversation messages for a key (used to reset a thread)."""

        self.repository.clear_messages(user_id)

    def count_messages(self, user_id: int) -> int:
        """Total stored messages for a user."""

        return self.repository.count_messages(user_id)

    def has_contact_message_between(self, user_id: int, after: datetime, before: datetime) -> bool:
        """Whether fresh contact context arrived after a draft was created."""
        return self.repository.has_contact_message_between(user_id, after, before)

    def messages_slice(self, user_id: int, *, offset: int, limit: int) -> list[ConversationMessage]:
        """Return messages oldest-first within [offset, offset+limit)."""

        return self.repository.list_messages_asc(user_id, offset=offset, limit=limit)

    def messages_before(
        self, user_id: int, *, before_id: int | None, limit: int
    ) -> tuple[list[ConversationMessage], bool]:
        """Return a latest/older page, oldest-first, plus whether more older rows exist."""

        return self.repository.list_messages_before(user_id, before_id=before_id, limit=limit)

    def count_owner_messages(self, user_id: int) -> int:
        """Total owner-authored (real human) replies for a contact."""

        return self.repository.count_owner_messages(user_id)

    def owner_messages_slice(
        self, user_id: int, *, offset: int, limit: int
    ) -> list[ConversationMessage]:
        """Return owner-authored messages oldest-first within [offset, offset+limit)."""

        return self.repository.list_owner_messages_asc(user_id, offset=offset, limit=limit)

    def owner_messages_after_id(
        self, user_ids: set[int], *, after_id: int, limit: int
    ) -> list[ConversationMessage]:
        """Owner-authored messages newer than an aggregate style watermark."""
        return self.repository.list_owner_messages_after_id(
            user_ids, after_id=after_id, limit=limit
        )

    def get_style_profile(self, user_id: int) -> ContactStyleProfile | None:
        """Return the learned owner-style profile for a contact."""

        return self.repository.get_style_profile(user_id)

    def set_style_profile(
        self,
        user_id: int,
        profile: str,
        covered_count: int = 0,
        now: datetime | None = None,
    ) -> ContactStyleProfile:
        """Persist a learned owner-style profile for a contact."""

        ensure_contact_key(user_id)
        item = ContactStyleProfile(
            user_id=user_id,
            profile=profile,
            updated_at=now or datetime.now().astimezone(),
            covered_count=covered_count,
        )
        return self.repository.set_style_profile(item)

    def delete_style_profile(self, user_id: int) -> None:
        """Remove the learned owner-style profile for a contact."""

        self.repository.delete_style_profile(user_id)

    def get_owner_style_profile(self, scope_key: str) -> OwnerStyleProfile | None:
        """Return a global or relationship/persona owner-style profile."""
        return self.repository.get_owner_style_profile(scope_key)

    def set_owner_style_profile(
        self,
        scope_key: str,
        profile: str,
        covered_through_message_id: int,
        now: datetime | None = None,
    ) -> OwnerStyleProfile:
        """Persist a global or relationship/persona owner-style profile."""
        item = OwnerStyleProfile(
            scope_key=scope_key,
            profile=profile,
            updated_at=now or datetime.now().astimezone(),
            covered_through_message_id=covered_through_message_id,
        )
        return self.repository.set_owner_style_profile(item)

    # ── Semantic recall (Phase 13) ────────────────────────────────────────────

    def add_message_embedding(self, message_id: int, user_id: int, embedding: bytes) -> None:
        ensure_contact_key(user_id)
        self.repository.add_message_embedding(message_id, user_id, embedding)

    def get_recall_watermark(self, user_id: int) -> int:
        return self.repository.get_recall_watermark(user_id)

    def set_recall_watermark(self, user_id: int, watermark_id: int) -> None:
        ensure_contact_key(user_id)
        self.repository.set_recall_watermark(user_id, watermark_id)

    def list_unindexed_messages(
        self, user_id: int, after_id: int, limit: int, min_chars: int
    ) -> list[ConversationMessage]:
        return self.repository.list_unindexed_messages(
            user_id, after_id=after_id, limit=limit, min_chars=min_chars
        )

    def list_embeddings_for_user(self, user_id: int) -> list[tuple[int, bytes]]:
        return self.repository.list_embeddings_for_user(user_id)

    def recall_index_stats(self) -> tuple[int, int]:
        """Return (total indexed messages, number of contacts with a recall index)."""
        return self.repository.recall_index_stats()

    def list_messages_by_ids(
        self, user_id: int, message_ids: set[int]
    ) -> list[ConversationMessage]:
        return self.repository.list_messages_by_ids(user_id, message_ids)

    def as_chat_messages(self, user_id: int) -> list[dict[str, str]]:
        """Return memory in LLM chat message format."""

        messages = self.recent_messages(user_id)
        return [{"role": message.role, "content": message.content} for message in messages]

    # ── Assistant history search (WI-1.4) ─────────────────────────────────────
    #
    # The mirror image of the recall methods above, guarded the other way: these refuse a
    # contact id, so a bug can never index or search a contact's messages through this path
    # (and the guarded contact methods above can never touch an assistant's).

    def add_assistant_message_embedding(self, message_id: int, key: int, embedding: bytes) -> None:
        ensure_assistant_key(key)
        self.repository.add_message_embedding(message_id, key, embedding)

    def get_assistant_recall_watermark(self, key: int) -> int:
        ensure_assistant_key(key)
        return self.repository.get_recall_watermark(key)

    def set_assistant_recall_watermark(self, key: int, watermark_id: int) -> None:
        ensure_assistant_key(key)
        self.repository.set_recall_watermark(key, watermark_id)

    def list_unindexed_assistant_messages(
        self, key: int, *, after_id: int, limit: int, min_chars: int
    ) -> list[ConversationMessage]:
        ensure_assistant_key(key)
        return self.repository.list_unindexed_messages(
            key, after_id=after_id, limit=limit, min_chars=min_chars
        )

    def list_assistant_embeddings(self, key: int) -> list[tuple[int, bytes]]:
        ensure_assistant_key(key)
        return self.repository.list_embeddings_for_user(key)

    def list_assistant_messages_by_ids(
        self, key: int, message_ids: set[int]
    ) -> list[ConversationMessage]:
        ensure_assistant_key(key)
        return self.repository.list_messages_by_ids(key, message_ids)

    def list_assistant_messages_around(
        self, key: int, anchor_id: int, *, before: int, after: int
    ) -> list[ConversationMessage]:
        ensure_assistant_key(key)
        return self.repository.list_messages_around(key, anchor_id, before=before, after=after)

    def clear_assistant_history(self, key: int) -> None:
        """Every message and every indexed embedding of one profile's thread (WI-3.10 wipe)."""

        ensure_assistant_key(key)
        self.repository.clear_messages(key)
        self.repository.clear_embeddings(key)
