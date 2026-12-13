"""Conservative, owner-reviewable draft-to-owner reply pairing (Phase 21A)."""

from __future__ import annotations

from datetime import timedelta

from app.database.repositories.owner_reply_pairs import OwnerReplyPairsRepository
from app.models.memory import ConversationMessage
from app.models.owner_reply_pair import OwnerReplyPair
from app.services.memory_service import MemoryService
from app.services.suggestions_service import SuggestionsService, decision_outcome

PAIRING_WINDOW = timedelta(hours=2)


class OwnerReplyPairingService:
    def __init__(
        self,
        repository: OwnerReplyPairsRepository,
        suggestions_service: SuggestionsService,
        memory_service: MemoryService,
    ) -> None:
        self.repository = repository
        self.suggestions_service = suggestions_service
        self.memory_service = memory_service

    def observe_owner_reply(self, message: ConversationMessage) -> OwnerReplyPair | None:
        """Propose a pair only when the conversation could not have changed underneath it."""
        if (
            message.id is None
            or message.role != "assistant"
            or message.authored_by != "owner"
            or not message.content.strip()
        ):
            return None
        suggestion = self.suggestions_service.single_pending(message.user_id)
        if suggestion is None:
            return None
        if message.created_at - suggestion.created_at > PAIRING_WINDOW:
            return None
        if message.created_at < suggestion.created_at:
            return None
        if self.memory_service.has_contact_message_between(
            message.user_id, suggestion.created_at, message.created_at
        ):
            return None
        return self.repository.add(
            suggestion_id=suggestion.id,
            user_id=message.user_id,
            owner_message_id=message.id,
            owner_reply_text=message.content,
        )

    def list_pending(self) -> list[OwnerReplyPair]:
        return self.repository.list_pending()

    def list_reviewable(self) -> list[OwnerReplyPair]:
        return self.repository.list_reviewable()

    def get(self, pair_id: int) -> OwnerReplyPair | None:
        return self.repository.get(pair_id)

    def confirm(self, pair_id: int) -> bool:
        pair = self.repository.get(pair_id)
        if pair is None or pair.status != "pending":
            return False
        suggestion = self.suggestions_service.get(pair.suggestion_id)
        if suggestion is None or suggestion.user_id != pair.user_id:
            return False
        return self.repository.resolve(
            pair, "confirmed", outcome=decision_outcome(suggestion, pair.owner_reply_text)
        )

    def reject(self, pair_id: int, reason: str | None = None) -> bool:
        pair = self.repository.get(pair_id)
        if pair is None or pair.status != "pending":
            return False
        return self.repository.resolve(pair, "rejected", reason or "pair_rejected")

    def retract(self, pair_id: int, reason: str | None = None) -> bool:
        """Remove an already-confirmed pairing from feedback and future learning."""
        pair = self.repository.get(pair_id)
        if pair is None or pair.status != "confirmed":
            return False
        return self.repository.resolve(pair, "retracted", reason or "owner_retracted_pair")
