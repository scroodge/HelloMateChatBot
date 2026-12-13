"""Coordinate live requests and the durable inbox across the bot and API threads."""

from __future__ import annotations

from dataclasses import dataclass

from app.services.contact_access import ContactAccess
from app.services.processing_status_service import ProcessingStatusService
from app.services.suggestions_service import SuggestionsService


@dataclass(frozen=True)
class DraftService:
    contacts: ContactAccess
    status: ProcessingStatusService
    inbox: SuggestionsService

    @property
    def lock(self):
        # The same synchronous critical section protects grant changes and publication.
        return self.contacts.repository.lock

    def begin(self, user_id: int, message: str) -> str:
        """Reserve the conversation version before any debounce, download or model call."""
        with self.lock:
            self.inbox.supersede_pending(user_id)
            return self.status.begin(user_id, message)

    def stop(self, user_id: int) -> None:
        with self.lock:
            self.status.cancel(user_id)
            self.inbox.supersede_pending(user_id)
