"""Repository tests for closed task occurrences (WI-3.12)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.database.db import Database

OWNER = 100000001
OTHER = 100000002


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


@pytest.fixture()
def db(tmp_path: Path):
    with Database(f"sqlite:///{tmp_path / 'task_runs.db'}") as database:
        yield database


def test_add_then_list_round_trips(db: Database) -> None:
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OWNER,
        due_at=utc(2026, 6, 1, 9, 0),
        status="done",
        completed_at=utc(2026, 6, 1, 9, 5),
    )
    (run,) = db.assistant_task_runs.list_for_task(OWNER, 1)
    assert run.task_id == 1
    assert run.owner_id == OWNER
    assert run.due_at == utc(2026, 6, 1, 9, 0)
    assert run.status == "done"
    assert run.completed_at == utc(2026, 6, 1, 9, 5)


def test_list_for_task_is_newest_first_and_respects_limit(db: Database) -> None:
    for day in range(1, 6):
        db.assistant_task_runs.add(
            task_id=1,
            owner_id=OWNER,
            due_at=utc(2026, 6, day, 9, 0),
            status="done",
            completed_at=utc(2026, 6, day, 9, 5),
        )
    recent = db.assistant_task_runs.list_for_task(OWNER, 1, limit=3)
    assert [r.due_at.day for r in recent] == [5, 4, 3]


def test_list_for_task_is_scoped_to_the_owner_and_task(db: Database) -> None:
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OWNER,
        due_at=utc(2026, 6, 1, 9, 0),
        status="done",
        completed_at=utc(2026, 6, 1, 9, 5),
    )
    db.assistant_task_runs.add(
        task_id=2,
        owner_id=OWNER,
        due_at=utc(2026, 6, 1, 9, 0),
        status="done",
        completed_at=utc(2026, 6, 1, 9, 5),
    )
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OTHER,
        due_at=utc(2026, 6, 1, 9, 0),
        status="done",
        completed_at=utc(2026, 6, 1, 9, 5),
    )
    assert len(db.assistant_task_runs.list_for_task(OWNER, 1)) == 1
    assert len(db.assistant_task_runs.list_for_task(OWNER, 2)) == 1
    assert len(db.assistant_task_runs.list_for_task(OTHER, 1)) == 1


def test_stats_for_task_counts_by_status(db: Database) -> None:
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OWNER,
        due_at=utc(2026, 6, 1, 9, 0),
        status="done",
        completed_at=utc(2026, 6, 1, 9, 5),
    )
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OWNER,
        due_at=utc(2026, 6, 2, 9, 0),
        status="missed",
        completed_at=utc(2026, 6, 2, 10, 0),
    )
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OWNER,
        due_at=utc(2026, 6, 3, 9, 0),
        status="done",
        completed_at=utc(2026, 6, 3, 9, 5),
    )
    assert db.assistant_task_runs.stats_for_task(OWNER, 1) == {"done": 2, "missed": 1}


def test_stats_for_task_with_no_runs_is_zero(db: Database) -> None:
    assert db.assistant_task_runs.stats_for_task(OWNER, 999) == {"done": 0, "missed": 0}


def test_delete_all_for_owner_only_touches_that_owner(db: Database) -> None:
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OWNER,
        due_at=utc(2026, 6, 1, 9, 0),
        status="done",
        completed_at=utc(2026, 6, 1, 9, 5),
    )
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OTHER,
        due_at=utc(2026, 6, 1, 9, 0),
        status="done",
        completed_at=utc(2026, 6, 1, 9, 5),
    )
    deleted = db.assistant_task_runs.delete_all_for_owner(OWNER)
    assert deleted == 1
    assert db.assistant_task_runs.list_for_task(OWNER, 1) == []
    assert len(db.assistant_task_runs.list_for_task(OTHER, 1)) == 1


def test_delete_older_than_prunes_across_every_owner(db: Database) -> None:
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OWNER,
        due_at=utc(2026, 1, 1, 9, 0),
        status="done",
        completed_at=utc(2026, 1, 1, 9, 5),
    )
    db.assistant_task_runs.add(
        task_id=1,
        owner_id=OTHER,
        due_at=utc(2026, 6, 1, 9, 0),
        status="done",
        completed_at=utc(2026, 6, 1, 9, 5),
    )
    cutoff = utc(2026, 6, 1, 9, 5) - timedelta(days=90)
    deleted = db.assistant_task_runs.delete_older_than(cutoff)
    assert deleted == 1
    assert db.assistant_task_runs.list_for_task(OWNER, 1) == []
    assert len(db.assistant_task_runs.list_for_task(OTHER, 1)) == 1
