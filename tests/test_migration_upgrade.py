"""Migration upgrade tests.

Do not run ``alembic upgrade`` from an empty database: the baseline revision is a no-op and a
later revision alters ``user_settings``, so an empty database fails. The recipe used here:
build the current schema with ``create_all``, remove what the revision under test adds, stamp
the previous head, add representative rows to existing tables, upgrade, and check the result.
"""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, insert, inspect, select

from alembic import command
from app.database.schema import (
    assistant_action_log,
    assistant_memories,
    assistant_profiles,
    assistant_tasks,
    metadata,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def upgrade_from(url: str, previous_head: str, added_tables: list[str], seed) -> None:
    """Recreate a database as it looked at ``previous_head`` and upgrade it to head."""

    engine = create_engine(url)
    metadata.create_all(engine)
    with engine.begin() as conn:
        for name in added_tables:
            conn.exec_driver_sql(f"DROP TABLE {name}")
        seed(conn)
    engine.dispose()

    cfg = Config()
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.stamp(cfg, previous_head)
    command.upgrade(cfg, "head")


def test_assistant_tasks_migration_keeps_existing_rows(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'upgrade.db'}"

    def seed(conn) -> None:
        conn.execute(
            insert(assistant_profiles).values(
                owner_id=100000001,
                name="english",
                persona="Ты учитель английского",
                created_at="2026-06-16T10:00:00+03:00",
            )
        )

    upgrade_from(
        url,
        "99aabbccdde0",
        ["assistant_tasks", "assistant_action_log", "assistant_memories"],
        seed,
    )

    engine = create_engine(url)
    inspector = inspect(engine)
    assert "assistant_tasks" in inspector.get_table_names()
    columns = {column["name"] for column in inspector.get_columns("assistant_tasks")}
    assert columns == {column.name for column in assistant_tasks.columns}
    indexes = {index["name"] for index in inspector.get_indexes("assistant_tasks")}
    assert {"idx_assistant_tasks_owner_status_check", "idx_assistant_tasks_owner_due"} <= indexes

    with engine.connect() as conn:
        profile = conn.execute(select(assistant_profiles)).one()
        assert (profile.owner_id, profile.name) == (100000001, "english")
        # The new table accepts an id beyond int4, as Telegram ids may.
        conn.execute(
            insert(assistant_tasks).values(
                owner_id=10_000_000_000_001,
                title="t",
                status="open",
                attempts=0,
                failure_count=0,
                source="command",
                created_at="2026-06-01T12:00:00+00:00",
                updated_at="2026-06-01T12:00:00+00:00",
            )
        )
    engine.dispose()


def test_action_log_migration_keeps_existing_tasks(tmp_path: Path) -> None:
    """The second assistant revision, applied on top of a database that already has tasks."""

    url = f"sqlite:///{tmp_path / 'upgrade_log.db'}"

    def seed(conn) -> None:
        conn.execute(
            insert(assistant_tasks).values(
                owner_id=100000001,
                title="существующая задача",
                status="open",
                attempts=0,
                failure_count=0,
                source="command",
                created_at="2026-06-01T12:00:00+00:00",
                updated_at="2026-06-01T12:00:00+00:00",
            )
        )

    upgrade_from(url, "aabbccddeef1", ["assistant_action_log", "assistant_memories"], seed)

    engine = create_engine(url)
    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("assistant_action_log")}
    assert columns == {column.name for column in assistant_action_log.columns}
    indexes = {index["name"] for index in inspector.get_indexes("assistant_action_log")}
    assert "idx_assistant_action_log_owner_created" in indexes
    with engine.connect() as conn:
        assert conn.execute(select(assistant_tasks.c.title)).scalar_one() == "существующая задача"
    engine.dispose()


def test_assistant_memories_migration_keeps_existing_rows(tmp_path: Path) -> None:
    """The third assistant revision, applied on top of a database that already has tasks."""

    url = f"sqlite:///{tmp_path / 'upgrade_memories.db'}"

    def seed(conn) -> None:
        conn.execute(
            insert(assistant_tasks).values(
                owner_id=100000001,
                title="существующая задача",
                status="open",
                attempts=0,
                failure_count=0,
                source="command",
                created_at="2026-06-01T12:00:00+00:00",
                updated_at="2026-06-01T12:00:00+00:00",
            )
        )

    upgrade_from(url, "bbccddeeff02", ["assistant_memories"], seed)

    engine = create_engine(url)
    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("assistant_memories")}
    assert columns == {column.name for column in assistant_memories.columns}
    indexes = {index["name"] for index in inspector.get_indexes("assistant_memories")}
    assert {
        "idx_assistant_memories_owner_retired",
        "idx_assistant_memories_owner_category",
    } <= indexes
    with engine.connect() as conn:
        assert conn.execute(select(assistant_tasks.c.title)).scalar_one() == "существующая задача"
        # An id beyond int4 is accepted, as Telegram ids may be, and recall_count defaults to 0.
        conn.execute(
            insert(assistant_memories).values(
                owner_id=10_000_000_000_001,
                content="Дочь зовут Варя",
                permanence="permanent",
                source="user_confirmed",
                created_at="2026-09-27T12:00:00+00:00",
                updated_at="2026-09-27T12:00:00+00:00",
            )
        )
        assert conn.execute(select(assistant_memories.c.recall_count)).scalar_one() == 0
    engine.dispose()
