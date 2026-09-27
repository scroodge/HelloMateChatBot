"""One closed occurrence of an assistant task (WI-3.12).

A recurring task's row rolls forward in place on each ``done`` (see ``AssistantTaskService.
complete``), so the row itself never remembers past occurrences. A run is the durable record of
one occurrence closing, either because the owner marked it done or because the heartbeat gave up
on it after the max follow-ups. One-off (non-recurring) tasks are not logged here: their own row
already keeps ``completed_at``/``gave_up_at`` permanently, so a run would just duplicate it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

TASK_RUN_STATUSES = ("done", "missed")


@dataclass(frozen=True, slots=True)
class AssistantTaskRun:
    """All datetimes are aware UTC."""

    id: int
    task_id: int
    owner_id: int
    due_at: datetime
    status: str  # "done" | "missed"
    completed_at: datetime
    created_at: datetime
