"""Owner-triggered gift analysis derived from a saved conversation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class GiftAnalysis:
    """One cached gift analysis per contact.

    ``result`` is the validated, owner-facing payload (ideas with verbatim
    citations). ``source_message_max_id`` is the newest message that was part of
    the analysed transcript, so the Mini App can flag an analysis as stale when
    new messages arrive. ``signals`` holds the merged per-chunk signals up to
    ``signals_max_id`` so a re-run only reads what arrived since.
    """

    user_id: int
    status: str
    result: dict[str, Any] | None
    message_count: int
    source_message_max_id: int
    signals: dict[str, list[dict[str, object]]] | None
    signals_max_id: int
    error: str | None
    created_at: datetime
    updated_at: datetime
