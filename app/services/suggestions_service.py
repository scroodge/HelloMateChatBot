"""Private drafts and explicit owner feedback in the Mini App."""

from __future__ import annotations

import logging
from datetime import datetime
from difflib import SequenceMatcher

from app.database.repositories.suggestions import SuggestionsRepository
from app.models.suggestions import Suggestion

logger = logging.getLogger(__name__)

MAX_FIELD_CHARS = 2000


class SuggestionsService:
    def __init__(
        self,
        repository: SuggestionsRepository,
        feedback_repository: object | None = None,
        *,
        enabled: bool = True,
    ) -> None:
        self.repository = repository
        self.feedback_repository = feedback_repository
        self.enabled = enabled

    def record(
        self,
        user_id: int,
        contact_message: str,
        draft_text: str,
        generation_trace_id: str | None = None,
    ) -> Suggestion | None:
        """Persist a new pending suggestion, superseding the contact's prior one."""
        if not self.enabled:
            return None
        contact_message = (contact_message or "").strip()[:MAX_FIELD_CHARS]
        draft_text = (draft_text or "").strip()[:MAX_FIELD_CHARS]
        if not contact_message or not draft_text:
            return None
        try:
            self.supersede_pending(user_id)
            suggestion = self.repository.add(
                user_id, contact_message, draft_text, generation_trace_id
            )
            self._event(suggestion.id, "suggestion_created")
            if generation_trace_id and self.feedback_repository is not None:
                self.feedback_repository.link_generation_run(generation_trace_id, suggestion.id)
            return suggestion
        except Exception:
            logger.exception("Failed to record suggestion for contact %s", user_id)
            return None

    def supersede_pending(self, user_id: int) -> None:
        """Close outdated drafts without treating them as rejected training examples."""
        for suggestion_id in self.repository.supersede_pending(user_id):
            self._event(suggestion_id, "superseded")

    def list_pending(self, limit: int = 100) -> list[Suggestion]:
        return self.repository.list_by_status("pending", limit=limit)

    def single_pending(self, user_id: int) -> Suggestion | None:
        return self.repository.single_pending(user_id)

    def get(self, suggestion_id: int) -> Suggestion | None:
        return self.repository.get(suggestion_id)

    def dismiss(self, suggestion_id: int, reason: str | None = None) -> None:
        self.repository.set_status(suggestion_id, "dismissed")
        self._event(suggestion_id, "dismissed", reason)

    def mark_saved(
        self,
        suggestion_id: int,
        *,
        kind: str = "positive",
        final_text: str | None = None,
        reason: str | None = None,
    ) -> None:
        suggestion = self.get(suggestion_id)
        if suggestion is None:
            return
        self.repository.set_status(suggestion_id, "saved")
        self._event(
            suggestion_id, "saved_positive" if kind == "positive" else "saved_negative", reason
        )
        if kind == "positive":
            self._record_decision(suggestion, final_text or suggestion.draft_text, reason)

    def copied(self, suggestion_id: int) -> None:
        self._event(suggestion_id, "copied")

    def viewed(self, suggestion_id: int) -> None:
        self._event(suggestion_id, "viewed")

    def accept(self, suggestion_id: int, final_text: str, reason: str | None = None) -> None:
        suggestion = self.get(suggestion_id)
        if suggestion is None:
            return
        self.repository.set_status(suggestion_id, "accepted")
        self._record_decision(suggestion, final_text, reason)

    def _record_decision(
        self,
        suggestion: Suggestion,
        final_text: str,
        reason: str | None,
    ) -> None:
        final_text = final_text.strip()[:MAX_FIELD_CHARS]
        if not final_text:
            return
        event_type = "accepted_as_is" if final_text == suggestion.draft_text else "accepted_edited"
        self._event(suggestion.id, event_type, reason)
        if self.feedback_repository is not None:
            self.feedback_repository.save_outcome(
                suggestion.id, **decision_outcome(suggestion, final_text)
            )

    def _event(self, suggestion_id: int | None, event_type: str, reason: str | None = None) -> None:
        if suggestion_id is not None and self.feedback_repository is not None:
            self.feedback_repository.add_feedback_event(suggestion_id, event_type, reason=reason)

    def count_pending(self) -> int:
        return self.repository.count_by_status("pending")


def decision_outcome(suggestion: Suggestion, final_text: str) -> dict:
    """Compute the same metrics for inbox decisions and explicitly reviewed owner replies."""
    final_text = final_text.strip()[:MAX_FIELD_CHARS]
    created = suggestion.created_at
    return {
        "final_text": final_text,
        "character_edit_distance": _levenshtein(suggestion.draft_text, final_text),
        "token_edit_distance": _token_distance(suggestion.draft_text, final_text),
        "semantic_similarity": SequenceMatcher(None, suggestion.draft_text, final_text).ratio(),
        "decision_seconds": max(0, round((datetime.now(created.tzinfo) - created).total_seconds())),
    }


def _levenshtein(left: str, right: str) -> int:
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for i, left_char in enumerate(left, 1):
        current = [i]
        for j, right_char in enumerate(right, 1):
            current.append(
                min(current[-1] + 1, previous[j] + 1, previous[j - 1] + (left_char != right_char))
            )
        previous = current
    return previous[-1]


def _token_distance(left: str, right: str) -> int:
    return _levenshtein(left.split(), right.split())
