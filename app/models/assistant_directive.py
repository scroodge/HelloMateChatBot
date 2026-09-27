"""Owner standing instructions for one assistant profile (WI-3.7)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class AssistantDirective:
    """One standing instruction ("Отвечай кратко"), scoped to a single profile.

    Unlike memory (shared across all of the owner's profiles), a directive belongs to exactly
    one profile: an "English teacher" persona and a "brainstorm" persona reasonably want
    different standing instructions.
    """

    id: int
    owner_id: int
    profile_id: int
    content: str
    priority: int
    created_at: datetime
    updated_at: datetime
