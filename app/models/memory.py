"""Conversation memory models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class ConversationMessage:
    """A stored chat message."""

    user_id: int
    role: str
    content: str
    created_at: datetime
    id: int | None = None
    # who actually authored the text: "contact", "owner" (real human reply), or
    # "bot" (AI-generated). Legacy rows are NULL/None.
    authored_by: str | None = None


@dataclass(frozen=True, slots=True)
class ConversationSummary:
    """Compressed older conversation context."""

    user_id: int
    summary: str
    updated_at: datetime
    covered_count: int = 0  # number of oldest messages already folded into the summary


@dataclass(frozen=True, slots=True)
class MemoryRefreshState:
    """Last known health of the derived memory for one contact."""

    user_id: int
    last_success_at: datetime | None
    last_attempt_at: datetime | None
    last_status: str = "ok"  # "ok" | "failed"
    last_error: str | None = None
    failed_attempts: int = 0
    retry_after: datetime | None = None


@dataclass(frozen=True, slots=True)
class ContactStyleProfile:
    """Learned description of how the owner writes to a specific contact."""

    user_id: int
    profile: str
    updated_at: datetime
    covered_count: int = 0  # number of owner messages already folded into the profile


@dataclass(frozen=True, slots=True)
class OwnerStyleProfile:
    """Learned owner style at the global or relationship/persona level."""

    scope_key: str
    profile: str
    updated_at: datetime
    covered_through_message_id: int = 0
