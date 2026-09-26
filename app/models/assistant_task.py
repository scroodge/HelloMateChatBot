"""Owner task model for the personal assistant."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

TASK_STATUSES = ("open", "done", "dropped")
TASK_SOURCES = ("command", "chat", "voice", "miniapp", "proposal")


@dataclass(frozen=True, slots=True)
class AssistantTask:
    """One owner task. All datetimes are aware UTC; ``None`` means "not set"."""

    id: int
    owner_id: int
    title: str
    status: str
    source: str
    created_at: datetime
    updated_at: datetime
    notes: str | None = None
    origin_ref: str | None = None
    profile_id: int | None = None
    due_at: datetime | None = None
    recurrence: str | None = None
    next_check_at: datetime | None = None
    attempts: int = 0
    max_attempts: int | None = None
    failure_count: int = 0
    last_notified_at: datetime | None = None
    gave_up_at: datetime | None = None
    lease_until: datetime | None = None
    lease_token: str | None = None
    completed_at: datetime | None = None
