"""Phase 21C owner-reviewed learning proposal lifecycle."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.db import Database
from app.services.examples_service import ContactExamplesService
from app.services.learning_proposals_service import LearningProposalsService


def _make_service(tmp_path):
    database = Database(f"sqlite:///{tmp_path / 'proposals.db'}")
    database.open()
    facts_service = MagicMock()
    facts_service.set_fact = AsyncMock(return_value="stored")
    return (
        database,
        LearningProposalsService(
            database.learning_proposals,
            ContactExamplesService(database.examples),
            facts_service,
        ),
        facts_service,
    )


@pytest.mark.asyncio
async def test_positive_example_requires_evidence_and_explicit_approval(tmp_path) -> None:
    database, service, _ = _make_service(tmp_path)
    with database:
        proposal = service.propose(
            42,
            "positive_example",
            {"contact_message": "Как день?", "reply_text": "Хорошо, а у тебя?"},
            {"source": "confirmed owner reply pair #7"},
        )
        assert database.examples.list_examples(42) == []

        assert await service.approve(proposal.id) is True
        examples = database.examples.list_examples(42)
        saved = service.repository.get(proposal.id)

    assert examples[0].reply_text == "Хорошо, а у тебя?"
    assert saved is not None
    assert saved.applied_reference == f"example:{examples[0].id}"


@pytest.mark.asyncio
async def test_rule_only_enters_prompt_after_owner_approval(tmp_path) -> None:
    database, service, _ = _make_service(tmp_path)
    with database:
        proposal = service.propose(
            42,
            "boundary",
            {"rule": "Не обещай встречу от имени владельца."},
            {"source": "owner correction in chat"},
        )
        assert service.approved_rules_block(42, "ru") == ""

        assert await service.approve(proposal.id) is True
        block = service.approved_rules_block(42, "ru")

    assert "Подтверждённые владельцем" in block
    assert "Не обещай встречу" in block


@pytest.mark.asyncio
async def test_fact_proposal_marks_the_fact_as_owner_confirmed(tmp_path) -> None:
    database, service, facts_service = _make_service(tmp_path)
    with database:
        proposal = service.propose(
            42,
            "fact_correction",
            {"key": "city", "value": "Минск"},
            {"source": "contact explicitly corrected city"},
        )
        assert await service.approve(proposal.id) is True

    facts_service.set_fact.assert_called_once_with(42, "city", "Минск", owner_confirmed=True)


# ---------------------------------------------------------------------------
# propose_fact_correction_if_new (WI-1.5 fast-follow): surfacing a "protected"
# conflict as a reviewable proposal instead of silently dropping it.
# ---------------------------------------------------------------------------


def test_protected_conflict_creates_a_pending_fact_correction(tmp_path) -> None:
    database, service, _ = _make_service(tmp_path)
    with database:
        proposal = service.propose_fact_correction_if_new(42, "city", "Минск", "Москва")

    assert proposal is not None
    assert proposal.kind == "fact_correction"
    assert proposal.payload == {"key": "city", "value": "Москва"}
    assert proposal.status == "pending"
    assert "Минск" in next(iter(proposal.evidence.values()))


def test_a_second_conflict_for_the_same_key_is_not_duplicated(tmp_path) -> None:
    database, service, _ = _make_service(tmp_path)
    with database:
        first = service.propose_fact_correction_if_new(42, "city", "Минск", "Москва")
        second = service.propose_fact_correction_if_new(42, "city", "Минск", "Гродно")

        assert first is not None
        assert second is None  # a pending proposal for this owner/key already exists
        assert len(service.list_reviewable()) == 1


def test_a_new_conflict_is_proposed_again_once_the_first_is_resolved(tmp_path) -> None:
    database, service, _ = _make_service(tmp_path)
    with database:
        first = service.propose_fact_correction_if_new(42, "city", "Минск", "Москва")
        service.reject(first.id)

        second = service.propose_fact_correction_if_new(42, "city", "Минск", "Гродно")

        assert second is not None


def test_conflicts_for_different_keys_or_owners_do_not_collide(tmp_path) -> None:
    database, service, _ = _make_service(tmp_path)
    with database:
        by_key = service.propose_fact_correction_if_new(42, "city", "Минск", "Москва")
        other_key = service.propose_fact_correction_if_new(42, "occupation", "врач", "юрист")
        other_owner = service.propose_fact_correction_if_new(43, "city", "Минск", "Москва")

        assert by_key is not None
        assert other_key is not None
        assert other_owner is not None
        assert len(service.list_reviewable()) == 3


# ---------------------------------------------------------------------------
# task_commitment (WI-3.8): the bridge between the pillars. Contact-authored text
# never reaches this path — only the owner's own words, via CommitmentExtractor.
# ---------------------------------------------------------------------------


def _make_service_with_tasks(tmp_path):
    database, service, _ = _make_service(tmp_path)
    task_service = MagicMock()
    task_service.create = MagicMock(return_value=MagicMock(id=99))
    service.task_service = task_service
    return database, service, task_service


def test_propose_commitment_keys_the_proposal_by_the_contact(tmp_path) -> None:
    database, service, _ = _make_service_with_tasks(tmp_path)
    with database:
        proposal = service.propose_commitment(
            owner_id=100000001,
            contact_user_id=555000001,
            contact_display_name="Анна",
            title="перезвонить Анне",
            due=None,
            owner_message="хорошо, перезвоню",
        )

    assert proposal.user_id == 555000001  # the contact, like every other proposal kind
    assert proposal.kind == "task_commitment"
    assert proposal.payload["owner_id"] == "100000001"
    assert proposal.payload["title"] == "перезвонить Анне"
    assert "due" not in proposal.payload
    assert proposal.evidence["owner_message"] == "хорошо, перезвоню"


@pytest.mark.asyncio
async def test_approving_a_commitment_creates_the_task_for_the_owner(tmp_path) -> None:
    from datetime import UTC, datetime

    database, service, task_service = _make_service_with_tasks(tmp_path)
    due = datetime(2026, 9, 27, 17, 0, tzinfo=UTC)
    with database:
        proposal = service.propose_commitment(
            owner_id=100000001,
            contact_user_id=555000001,
            contact_display_name="Анна",
            title="перезвонить Анне",
            due=due,
            owner_message="хорошо, перезвоню завтра",
        )

        assert await service.approve(proposal.id) is True

        task_service.create.assert_called_once_with(
            100000001,
            "перезвонить Анне",
            due,
            False,
            None,
            "proposal",
            origin_ref=f"proposal:{proposal.id}",
        )
        saved = service.repository.get(proposal.id)
    assert saved.applied_reference == "task:99"


@pytest.mark.asyncio
async def test_approving_a_commitment_without_a_wired_task_service_refuses(tmp_path) -> None:
    database, service, _ = _make_service(tmp_path)  # task_service defaults to None
    with database:
        proposal = service.propose_commitment(
            owner_id=100000001,
            contact_user_id=555000001,
            contact_display_name="Анна",
            title="перезвонить",
            due=None,
            owner_message="перезвоню",
        )

        assert await service.approve(proposal.id) is False
        assert service.repository.get(proposal.id).status == "pending"  # untouched


def test_a_commitment_proposal_needs_owner_id_and_title(tmp_path) -> None:
    database, service, _ = _make_service_with_tasks(tmp_path)
    with database:
        with pytest.raises(ValueError, match="require owner_id and title"):
            service.propose(42, "task_commitment", {"owner_id": "100000001"}, {"reason": "x"})
        with pytest.raises(ValueError, match="require owner_id and title"):
            service.propose(42, "task_commitment", {"title": "перезвонить"}, {"reason": "x"})
