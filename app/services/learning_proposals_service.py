"""Apply owner-approved learning proposals without silent prompt changes."""

from __future__ import annotations

from datetime import datetime

from app.models.learning_proposal import LearningProposal
from app.services.contact_access import work_is_current

_EXAMPLE_KINDS = {"positive_example": "positive", "negative_example": "negative"}
_RULE_KINDS = {"style_rule", "boundary"}
_FACT_KINDS = {"fact_confirmation", "fact_correction"}
_COMMITMENT_KINDS = {"task_commitment"}
_VALID_KINDS = frozenset(_EXAMPLE_KINDS) | _RULE_KINDS | _FACT_KINDS | _COMMITMENT_KINDS


class LearningProposalsService:
    def __init__(
        self,
        repository: object,
        examples_service: object,
        facts_service: object,
        task_service: object | None = None,
    ) -> None:
        self.repository = repository
        self.examples_service = examples_service
        self.facts_service = facts_service
        # WI-3.8; None keeps commitment proposals inert (approve() then refuses them).
        self.task_service = task_service

    def propose(
        self, user_id: int, kind: str, payload: dict[str, str], evidence: dict[str, str]
    ) -> LearningProposal:
        if kind not in _VALID_KINDS:
            raise ValueError(f"Unsupported learning proposal kind: {kind}")
        clean_payload = {
            key: value.strip()[:600] for key, value in payload.items() if value and value.strip()
        }
        clean_evidence = {
            key: value.strip()[:1200] for key, value in evidence.items() if value and value.strip()
        }
        if not clean_evidence:
            raise ValueError("Learning proposals require evidence")
        if kind in _EXAMPLE_KINDS and not {"contact_message", "reply_text"} <= clean_payload.keys():
            raise ValueError("Example proposals require contact_message and reply_text")
        if kind in _RULE_KINDS and not clean_payload.get("rule"):
            raise ValueError("Rule proposals require rule")
        if kind in _FACT_KINDS and not {"key", "value"} <= clean_payload.keys():
            raise ValueError("Fact proposals require key and value")
        if kind in _COMMITMENT_KINDS and not {"owner_id", "title"} <= clean_payload.keys():
            raise ValueError("Commitment proposals require owner_id and title")
        return self.repository.add(user_id, kind, clean_payload, clean_evidence)

    def list_reviewable(self) -> list[LearningProposal]:
        return self.repository.list_reviewable()

    def propose_fact_correction_if_new(
        self, user_id: int, key: str, existing_value: str, rejected_value: str
    ) -> LearningProposal | None:
        """WI-1.5 fast-follow: surface a suppressed conflicting fact write for owner review.

        An auto-extraction that conflicted with an owner-confirmed fact is not silently lost
        (see ``ContactFactsService.set_fact``'s "protected" outcome) nor silently applied; it
        becomes a ``fact_correction`` proposal the owner can approve or reject in the Mini App.
        Returns ``None`` (no new proposal) if one for this exact owner/key is already pending,
        so a recurring conflict does not spam the review queue with duplicates.
        """
        already_pending = any(
            proposal.status == "pending"
            and proposal.kind == "fact_correction"
            and proposal.user_id == user_id
            and proposal.payload.get("key") == key
            for proposal in self.repository.list_reviewable()
        )
        if already_pending:
            return None
        try:
            return self.propose(
                user_id,
                "fact_correction",
                {"key": key, "value": rejected_value},
                {"reason": f"Текущее значение подтверждено владельцем: {existing_value}"},
            )
        except ValueError:
            return None

    def propose_commitment(
        self,
        *,
        owner_id: int,
        contact_user_id: int,
        contact_display_name: str,
        title: str,
        due: datetime | None,
        owner_message: str,
    ) -> LearningProposal:
        """WI-3.8: a promise found in the owner's own message, awaiting owner approval.

        ``contact_user_id`` stays the proposal's ``user_id`` (matching every other proposal
        kind: it says which contact conversation this is about); ``owner_id`` — a different
        identity space entirely — travels in the payload, since only the owner side can ever
        own an assistant task.
        """
        payload = {"owner_id": str(owner_id), "title": title, "contact_name": contact_display_name}
        if due is not None:
            payload["due"] = due.isoformat()
        return self.propose(
            contact_user_id, "task_commitment", payload, {"owner_message": owner_message}
        )

    async def approve(self, proposal_id: int) -> bool:
        proposal = self.repository.get(proposal_id)
        if proposal is None or proposal.status != "pending":
            return False
        reference = None
        if proposal.kind in _EXAMPLE_KINDS:
            example = self.examples_service.add_example(
                proposal.user_id,
                proposal.payload["contact_message"],
                proposal.payload["reply_text"],
                _EXAMPLE_KINDS[proposal.kind],
            )
            reference = f"example:{example.id}"
        elif proposal.kind in _FACT_KINDS:
            await self.facts_service.set_fact(
                proposal.user_id,
                proposal.payload["key"],
                proposal.payload["value"],
                owner_confirmed=True,
            )
            if not work_is_current():
                return False
            reference = f"fact:{proposal.payload['key']}"
        elif proposal.kind in _COMMITMENT_KINDS:
            if self.task_service is None:
                return False
            due_raw = proposal.payload.get("due")
            due = datetime.fromisoformat(due_raw) if due_raw else None
            task = self.task_service.create(
                int(proposal.payload["owner_id"]),
                proposal.payload["title"],
                due,
                False,
                None,
                "proposal",
                origin_ref=f"proposal:{proposal_id}",
            )
            reference = f"task:{task.id}"
        self.repository.resolve(proposal_id, "approved", reference)
        return True

    def reject(self, proposal_id: int) -> bool:
        proposal = self.repository.get(proposal_id)
        if proposal is None or proposal.status != "pending":
            return False
        self.repository.resolve(proposal_id, "rejected")
        return True

    def approved_rules_block(self, user_id: int, language: str) -> str:
        rules = [
            proposal
            for proposal in self.repository.list_reviewable()
            if proposal.user_id == user_id
            and proposal.status == "approved"
            and proposal.kind in _RULE_KINDS
        ]
        if not rules:
            return ""
        header = (
            "Подтверждённые владельцем правила для этого контакта:"
            if language == "ru"
            else "Owner-approved rules for this contact:"
        )
        return " " + header + " " + " ".join(f"- {proposal.payload['rule']}" for proposal in rules)
