"""Commitment extraction from the owner's own contact messages (WI-3.8)."""

from __future__ import annotations

from datetime import UTC, datetime, time
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from app.services.commitment_extractor import (
    PURPOSE,
    CommitmentExtractor,
    parse_model_output,
)

MINSK = ZoneInfo("Europe/Minsk")
MESSAGE = "хорошо, я перезвоню тебе завтра в 5"


def local(y, mo, d, h, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=MINSK).astimezone(UTC)


NOW = local(2026, 9, 26, 14, 0)


# -- output validation ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            '{"is_commitment": true, "title": "перезвонить", "when": "завтра в 5"}',
            (True, "перезвонить", "завтра в 5"),
        ),
        (
            '```json\n{"is_commitment": true, "title": "перезвонить", "when": "завтра в 5"}\n```',
            (True, "перезвонить", "завтра в 5"),
        ),
        ('{"is_commitment": false, "title": "", "when": null}', (False, "", None)),
        ('{"is_commitment": false}', (False, "", None)),
        (
            '{"is_commitment": true, "title": "перезвонить  \\n", "when": "  завтра  в 5 "}',
            (True, "перезвонить", "завтра в 5"),
        ),
    ],
)
def test_valid_model_output(raw, expected) -> None:
    result = parse_model_output(raw, MESSAGE)
    assert (result.is_commitment, result.title, result.when) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "не знаю",
        "{not json}",
        "[1, 2]",
        '{"is_commitment": "yes", "title": "x"}',
        '{"title": "x", "when": null}',
        '{"is_commitment": true, "title": "", "when": null}',
        '{"is_commitment": true, "title": 5, "when": null}',
        '{"is_commitment": true, "title": "x", "when": 12}',
    ],
)
def test_malformed_model_output_is_unclear(raw) -> None:
    assert parse_model_output(raw, MESSAGE) is None


def test_a_time_the_model_invented_is_dropped() -> None:
    raw = '{"is_commitment": true, "title": "перезвонить", "when": "1 января 2020 в 3 ночи"}'
    result = parse_model_output(raw, MESSAGE)
    assert result.when is None


def test_the_time_copy_is_case_and_space_insensitive() -> None:
    raw = '{"is_commitment": true, "title": "перезвонить", "when": "ЗАВТРА  в 5"}'
    result = parse_model_output(raw, MESSAGE)
    assert result.when == "ЗАВТРА в 5"


# -- pre-filter ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "candidate"),
    [
        ("я перезвоню тебе завтра", True),
        ("хорошо, отправлю документы вечером", True),
        ("I'll call you back tomorrow", True),
        ("I will send you the file tonight", True),
        ("see you Friday", True),
        ("окей, договорились", False),
        ("как дела?", False),
        ("спасибо большое!", False),
        ("ахаха это смешно", False),
    ],
)
def test_the_prefilter(text, candidate) -> None:
    assert CommitmentExtractor.classify(text).is_candidate is candidate


# -- extract() ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_asks_the_model_and_parses_its_reply() -> None:
    llm = MagicMock()
    llm.complete = AsyncMock(
        return_value='{"is_commitment": true, "title": "перезвонить", "when": "завтра в 5"}'
    )
    extractor = CommitmentExtractor(llm)

    commitment = await extractor.extract(555000001, MESSAGE)

    assert commitment.is_commitment is True
    assert commitment.title == "перезвонить"
    kwargs = llm.complete.await_args.kwargs
    assert kwargs["purpose"] == PURPOSE == "commitment_extraction"
    assert kwargs["contact_user_id"] == 555000001


@pytest.mark.asyncio
async def test_extract_returns_none_for_unreadable_output() -> None:
    llm = MagicMock()
    llm.complete = AsyncMock(return_value="not json at all")
    extractor = CommitmentExtractor(llm)

    assert await extractor.extract(555000001, MESSAGE) is None


# -- schedule_proposal() end to end (fire-and-forget) --------------------------------------


class FakeProposals:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.raise_error = False

    def propose_commitment(self, **kwargs) -> None:
        if self.raise_error:
            raise ValueError("boom")
        self.calls.append(kwargs)


async def _run_and_wait(extractor: CommitmentExtractor, **kwargs) -> None:
    extractor.schedule_proposal(**kwargs)
    if extractor._tasks:
        await next(iter(extractor._tasks))


@pytest.mark.asyncio
async def test_a_real_commitment_creates_a_proposal_with_a_resolved_due_time() -> None:
    llm = MagicMock()
    llm.complete = AsyncMock(
        return_value='{"is_commitment": true, "title": "перезвонить", "when": "завтра в 5"}'
    )
    extractor = CommitmentExtractor(llm)
    proposals = FakeProposals()

    await _run_and_wait(
        extractor,
        owner_id=100000001,
        contact_user_id=555000001,
        contact_display_name="Анна",
        text=MESSAGE,
        now=NOW,
        zone=MINSK,
        default_time=time(9, 0),
        proposals_service=proposals,
    )

    assert len(proposals.calls) == 1
    call = proposals.calls[0]
    assert call["owner_id"] == 100000001
    assert call["contact_user_id"] == 555000001
    assert call["contact_display_name"] == "Анна"
    assert call["title"] == "перезвонить"
    assert call["due"] == local(2026, 9, 27, 5, 0)  # the grammar's own resolution of "в 5"
    assert call["owner_message"] == MESSAGE


@pytest.mark.asyncio
async def test_a_commitment_without_a_resolvable_time_proposes_an_untimed_task() -> None:
    llm = MagicMock()
    llm.complete = AsyncMock(
        return_value='{"is_commitment": true, "title": "отправить документы", "when": null}'
    )
    extractor = CommitmentExtractor(llm)
    proposals = FakeProposals()

    await _run_and_wait(
        extractor,
        owner_id=100000001,
        contact_user_id=555000001,
        contact_display_name=None,
        text="хорошо, отправлю документы",
        now=NOW,
        zone=MINSK,
        default_time=time(9, 0),
        proposals_service=proposals,
    )

    assert proposals.calls[0]["due"] is None
    assert proposals.calls[0]["contact_display_name"] == "555000001"  # falls back to the id


@pytest.mark.asyncio
async def test_ordinary_chat_never_calls_the_model() -> None:
    llm = MagicMock()
    llm.complete = AsyncMock()
    extractor = CommitmentExtractor(llm)
    proposals = FakeProposals()

    extractor.schedule_proposal(
        owner_id=100000001,
        contact_user_id=555000001,
        contact_display_name="Анна",
        text="как твои дела сегодня?",
        now=NOW,
        zone=MINSK,
        default_time=time(9, 0),
        proposals_service=proposals,
    )

    assert extractor._tasks == set()  # never even scheduled
    llm.complete.assert_not_called()


@pytest.mark.asyncio
async def test_the_model_saying_no_commitment_proposes_nothing() -> None:
    llm = MagicMock()
    llm.complete = AsyncMock(return_value='{"is_commitment": false, "title": "", "when": null}')
    extractor = CommitmentExtractor(llm)
    proposals = FakeProposals()

    await _run_and_wait(
        extractor,
        owner_id=100000001,
        contact_user_id=555000001,
        contact_display_name="Анна",
        text=MESSAGE,
        now=NOW,
        zone=MINSK,
        default_time=time(9, 0),
        proposals_service=proposals,
    )

    assert proposals.calls == []


@pytest.mark.asyncio
async def test_a_model_failure_never_raises() -> None:
    llm = MagicMock()
    llm.complete = AsyncMock(side_effect=RuntimeError("model down"))
    extractor = CommitmentExtractor(llm)
    proposals = FakeProposals()

    await _run_and_wait(
        extractor,
        owner_id=100000001,
        contact_user_id=555000001,
        contact_display_name="Анна",
        text=MESSAGE,
        now=NOW,
        zone=MINSK,
        default_time=time(9, 0),
        proposals_service=proposals,
    )

    assert proposals.calls == []  # logged, not raised


@pytest.mark.asyncio
async def test_a_validation_error_from_the_proposals_service_is_swallowed() -> None:
    llm = MagicMock()
    llm.complete = AsyncMock(
        return_value='{"is_commitment": true, "title": "перезвонить", "when": null}'
    )
    extractor = CommitmentExtractor(llm)
    proposals = FakeProposals()
    proposals.raise_error = True

    await _run_and_wait(
        extractor,
        owner_id=100000001,
        contact_user_id=555000001,
        contact_display_name="Анна",
        text=MESSAGE,
        now=NOW,
        zone=MINSK,
        default_time=time(9, 0),
        proposals_service=proposals,
    )  # must not raise
