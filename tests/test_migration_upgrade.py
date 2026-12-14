"""Migration upgrade tests.

Do not run ``alembic upgrade`` from an empty database: the baseline revision is a no-op and a
later revision alters ``user_settings``, so an empty database fails. The recipe used here:
build the current schema with ``create_all``, remove what the revision under test adds, stamp
the previous head, add representative rows to existing tables, upgrade, and check the result.
"""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from sqlalchemy import (
    Column,
    Integer,
    LargeBinary,
    MetaData,
    Table,
    Text,
    create_engine,
    insert,
    inspect,
    select,
)

from alembic import command
from app.database.schema import (
    assistant_action_log,
    assistant_directives,
    assistant_memories,
    assistant_profiles,
    assistant_task_runs,
    assistant_tasks,
    conversation_message_embeddings,
    conversation_messages,
    gift_analyses,
    memory_refresh_state,
    metadata,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def upgrade_from(
    url: str,
    previous_head: str,
    added_tables: list[str],
    seed,
    *,
    drop_indexes: tuple[str, ...] = (),
    drop_columns: dict[str, tuple[str, ...]] | None = None,
) -> None:
    """Recreate a database as it looked at ``previous_head`` and upgrade it to head.

    ``create_all`` always builds *today's* schema, so a revision under test that only adds a
    column to an existing table (rather than a whole new table) needs that column (and any index
    on it) removed too, via ``drop_indexes``/``drop_columns``, to reproduce the prior shape.
    """

    engine = create_engine(url)
    metadata.create_all(engine)
    with engine.begin() as conn:
        for name in {*added_tables, "contact_access", "gift_analyses", "memory_refresh_state"}:
            conn.exec_driver_sql(f"DROP TABLE {name}")
        for index in drop_indexes:
            conn.exec_driver_sql(f"DROP INDEX {index}")
        for table, columns in (drop_columns or {}).items():
            for column in columns:
                conn.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")
        seed(conn)
    engine.dispose()

    cfg = Config()
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.stamp(cfg, previous_head)
    command.upgrade(cfg, "head")


# conversation_messages/conversation_message_embeddings.scope arrives in dd0011223344 and
# .embedding_model/.embedding_dim in ff2233445566, both after every revision the tests below
# stamp; create_all() always builds today's full schema, so each must roll all of it back first.
_SCOPE_ROLLBACK = {
    "drop_indexes": ("idx_conversation_messages_scope_user", "idx_message_embeddings_scope_user"),
    "drop_columns": {
        "conversation_messages": ("scope",),
        "conversation_message_embeddings": ("scope", "embedding_model", "embedding_dim"),
    },
}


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
        [
            "assistant_tasks",
            "assistant_action_log",
            "assistant_memories",
            "assistant_directives",
            "assistant_task_runs",
        ],
        seed,
        **_SCOPE_ROLLBACK,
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

    upgrade_from(
        url,
        "aabbccddeef1",
        [
            "assistant_action_log",
            "assistant_memories",
            "assistant_directives",
            "assistant_task_runs",
        ],
        seed,
        **_SCOPE_ROLLBACK,
    )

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

    upgrade_from(
        url,
        "bbccddeeff02",
        ["assistant_memories", "assistant_directives", "assistant_task_runs"],
        seed,
        **_SCOPE_ROLLBACK,
    )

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


def test_conversation_scope_migration_backfills_from_the_sign_of_user_id(tmp_path: Path) -> None:
    """WI-1.7 step 2: the assistant's own history gets its own explicit scope."""

    url = f"sqlite:///{tmp_path / 'upgrade_scope.db'}"
    engine = create_engine(url)

    # The pre-migration shape of the two tables (no ``scope`` column yet).
    old_meta = MetaData()
    old_messages = Table(
        "conversation_messages",
        old_meta,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("user_id", Integer, nullable=False),
        Column("role", Text, nullable=False),
        Column("content", Text, nullable=False),
        Column("created_at", Text, nullable=False),
        Column("authored_by", Text),
    )
    old_embeddings = Table(
        "conversation_message_embeddings",
        old_meta,
        Column("message_id", Integer, primary_key=True, autoincrement=False),
        Column("user_id", Integer, nullable=False),
        Column("embedding", LargeBinary, nullable=False),
    )
    old_meta.create_all(engine)
    metadata.create_all(engine)  # everything else, at the shape of ccddeeff0003 (unaffected)
    with engine.begin() as conn:
        # assistant_directives and assistant_task_runs arrive in later revisions than this test
        # targets (ee11223344ff and 16dbf43cff97 respectively); gift_analyses is even newer.
        conn.exec_driver_sql("DROP TABLE contact_access")
        conn.exec_driver_sql("DROP TABLE assistant_directives")
        conn.exec_driver_sql("DROP TABLE assistant_task_runs")
        conn.exec_driver_sql("DROP TABLE gift_analyses")
        conn.exec_driver_sql("DROP TABLE memory_refresh_state")

    contact_id, assistant_id = 555000001, -(10_000_000_000_000 + 7)
    with engine.begin() as conn:
        conn.execute(
            insert(old_messages).values(
                id=1,
                user_id=contact_id,
                role="user",
                content="привет",
                created_at="2026-09-01T10:00:00+00:00",
            )
        )
        conn.execute(
            insert(old_messages).values(
                id=2,
                user_id=assistant_id,
                role="user",
                content="как дела",
                created_at="2026-09-01T10:00:00+00:00",
            )
        )
        conn.execute(
            insert(old_embeddings).values(message_id=1, user_id=contact_id, embedding=b"\x00" * 8)
        )
        conn.execute(
            insert(old_embeddings).values(message_id=2, user_id=assistant_id, embedding=b"\x00" * 8)
        )
    engine.dispose()

    cfg = Config()
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.stamp(cfg, "ccddeeff0003")
    command.upgrade(cfg, "head")

    engine = create_engine(url)
    inspector = inspect(engine)
    columns = {c["name"] for c in inspector.get_columns("conversation_messages")}
    assert columns == {c.name for c in conversation_messages.columns}
    columns = {c["name"] for c in inspector.get_columns("conversation_message_embeddings")}
    assert columns == {c.name for c in conversation_message_embeddings.columns}
    assert "idx_conversation_messages_scope_user" in {
        i["name"] for i in inspector.get_indexes("conversation_messages")
    }
    assert "idx_message_embeddings_scope_user" in {
        i["name"] for i in inspector.get_indexes("conversation_message_embeddings")
    }

    with engine.connect() as conn:
        rows = conn.execute(select(conversation_messages.c.id, conversation_messages.c.scope)).all()
        assert {row.id: row.scope for row in rows} == {1: "contact", 2: "assistant"}
        emb_rows = conn.execute(
            select(
                conversation_message_embeddings.c.message_id,
                conversation_message_embeddings.c.scope,
            )
        ).all()
        assert {row.message_id: row.scope for row in emb_rows} == {1: "contact", 2: "assistant"}
        # A fresh write from the running app still gets the right scope (repository logic, not
        # just the backfill), and old rows keep their content untouched.
        conn.execute(
            insert(conversation_messages).values(
                user_id=assistant_id,
                role="assistant",
                content="привет!",
                created_at="2026-09-01T10:01:00+00:00",
                scope="assistant",
            )
        )
        assert (
            conn.execute(
                select(conversation_messages.c.content).where(conversation_messages.c.id == 1)
            ).scalar_one()
            == "привет"
        )
    engine.dispose()


def test_assistant_directives_migration_keeps_existing_rows(tmp_path: Path) -> None:
    """The directives revision, applied on top of a database that already has a task."""

    url = f"sqlite:///{tmp_path / 'upgrade_directives.db'}"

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

    upgrade_from(
        url,
        "dd0011223344",
        ["assistant_directives", "assistant_task_runs"],
        seed,
        drop_columns={"conversation_message_embeddings": ("embedding_model", "embedding_dim")},
    )

    engine = create_engine(url)
    inspector = inspect(engine)
    columns = {c["name"] for c in inspector.get_columns("assistant_directives")}
    assert columns == {c.name for c in assistant_directives.columns}
    indexes = {i["name"] for i in inspector.get_indexes("assistant_directives")}
    assert "idx_assistant_directives_owner_profile" in indexes
    with engine.connect() as conn:
        assert conn.execute(select(assistant_tasks.c.title)).scalar_one() == "существующая задача"
        conn.execute(
            insert(assistant_directives).values(
                owner_id=10_000_000_000_001,
                profile_id=7,
                content="Отвечай кратко",
                priority=0,
                created_at="2026-09-27T12:00:00+00:00",
                updated_at="2026-09-27T12:00:00+00:00",
            )
        )
    engine.dispose()


def test_embedding_provenance_migration_keeps_existing_vectors(tmp_path: Path) -> None:
    """The provenance revision: old vectors keep working, NULL until re-embedded."""

    url = f"sqlite:///{tmp_path / 'upgrade_provenance.db'}"

    def seed(conn) -> None:
        conn.execute(
            insert(conversation_messages).values(
                id=1,
                user_id=555000001,
                role="user",
                content="привет",
                created_at="2026-06-01T12:00:00+00:00",
                scope="contact",
            )
        )
        conn.execute(
            insert(conversation_message_embeddings).values(
                message_id=1, user_id=555000001, embedding=b"\x00" * 8, scope="contact"
            )
        )

    upgrade_from(
        url,
        "ee11223344ff",
        ["assistant_directives", "assistant_task_runs"],
        seed,
        drop_columns={"conversation_message_embeddings": ("embedding_model", "embedding_dim")},
    )

    engine = create_engine(url)
    inspector = inspect(engine)
    columns = {c["name"] for c in inspector.get_columns("conversation_message_embeddings")}
    assert columns == {c.name for c in conversation_message_embeddings.columns}

    with engine.connect() as conn:
        row = conn.execute(
            select(
                conversation_message_embeddings.c.embedding_model,
                conversation_message_embeddings.c.embedding_dim,
            )
        ).one()
        assert (row.embedding_model, row.embedding_dim) == (None, None)  # legacy row: unknown
    engine.dispose()


def test_assistant_task_runs_migration_keeps_existing_tasks(tmp_path: Path) -> None:
    """WI-3.12: the task-run-history revision, applied on top of a database with a real task."""

    url = f"sqlite:///{tmp_path / 'upgrade_task_runs.db'}"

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

    upgrade_from(
        url,
        "ff2233445566",
        ["assistant_task_runs"],
        seed,
    )

    engine = create_engine(url)
    inspector = inspect(engine)
    assert "assistant_task_runs" in inspector.get_table_names()
    columns = {c["name"] for c in inspector.get_columns("assistant_task_runs")}
    assert columns == {c.name for c in assistant_task_runs.columns}
    indexes = {i["name"] for i in inspector.get_indexes("assistant_task_runs")}
    assert {"idx_assistant_task_runs_task", "idx_assistant_task_runs_owner_created"} <= indexes

    with engine.connect() as conn:
        assert conn.execute(select(assistant_tasks.c.title)).scalar_one() == "существующая задача"
        conn.execute(
            insert(assistant_task_runs).values(
                task_id=1,
                owner_id=10_000_000_000_001,  # beyond int4, as Telegram ids may be
                due_at="2026-09-25T06:00:00+00:00",
                status="done",
                completed_at="2026-09-25T06:05:00+00:00",
                created_at="2026-09-25T06:05:00+00:00",
            )
        )
    engine.dispose()


def test_contact_migration_requires_explicit_approval(tmp_path: Path) -> None:
    from app.database.db import Database
    from app.database.schema import contact_access, user_profiles, user_settings

    url = f"sqlite:///{tmp_path / 'contact-upgrade.db'}"
    contact = 10_000_000_000_001
    when = "2026-09-27T12:00:00+00:00"

    def seed(conn) -> None:
        conn.execute(
            insert(user_profiles).values(
                user_id=contact, display_name="Test", created_at=when, last_seen_at=when
            )
        )
        conn.execute(insert(user_settings).values(user_id=100000003))
        for user_id in (contact, 100000004, -100000005):
            conn.execute(
                insert(conversation_messages).values(
                    user_id=user_id,
                    role="user",
                    content="synthetic",
                    created_at=when,
                    scope="contact" if user_id > 0 else "assistant",
                )
            )

    upgrade_from(url, "16dbf43cff97", [], seed)
    # Verify Alembic itself before Database.open() can import any missing identities.
    engine = create_engine(url)
    with engine.connect() as conn:
        migrated = conn.execute(select(contact_access)).mappings().all()
        assert {row["user_id"] for row in migrated} == {contact, 100000003, 100000004}
        assert all(row["approval_id"] is None and row["approved_by"] is None for row in migrated)
    engine.dispose()
    with Database(url) as db:
        rows = {r["user_id"]: r for r in db.contacts.list_contacts(False)}
        assert set(rows) == {contact, 100000003, 100000004}
        assert rows[contact]["display_name"] == "Test"
        assert all(r["source"] is None and r["discovered_at"] is None for r in rows.values())
        assert db.contacts.list_contacts(True) == []
        assert db.memory.count_messages(contact) == 1
        assert db.memory.count_messages(-100000005) == 1


def test_gift_analyses_migration_upgrade(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'gift-upgrade.db'}"
    contact = 100000002
    when = "2026-12-13T10:00:00+00:00"

    def seed(conn) -> None:
        conn.execute(
            insert(conversation_messages).values(
                user_id=contact,
                role="user",
                content="synthetic",
                created_at=when,
                scope="contact",
                authored_by="contact",
            )
        )

    upgrade_from(url, "2ab6e7dc9f01", ["gift_analyses"], seed)

    engine = create_engine(url)
    inspector = inspect(engine)
    assert "gift_analyses" in inspector.get_table_names()
    columns = {c["name"] for c in inspector.get_columns("gift_analyses")}
    assert columns == {c.name for c in gift_analyses.columns}
    with engine.connect() as conn:
        assert conn.execute(select(conversation_messages.c.content)).scalar_one() == "synthetic"
        conn.execute(
            insert(gift_analyses).values(
                user_id=contact,
                status="ready",
                created_at=when,
                updated_at=when,
            )
        )
        saved = conn.execute(
            select(
                gift_analyses.c.message_count,
                gift_analyses.c.source_message_max_id,
                gift_analyses.c.signals,
                gift_analyses.c.signals_max_id,
            )
        ).one()
        assert saved == (0, 0, None, 0)
    engine.dispose()


def test_memory_refresh_state_migration_upgrade(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'memory-refresh-upgrade.db'}"
    contact = 100000002
    when = "2026-12-13T10:00:00+00:00"

    def seed(conn) -> None:
        conn.execute(
            insert(conversation_messages).values(
                user_id=contact,
                role="user",
                content="synthetic",
                created_at=when,
                scope="contact",
                authored_by="contact",
            )
        )

    upgrade_from(url, "e7f8a9b0c1d2", ["memory_refresh_state"], seed)

    engine = create_engine(url)
    inspector = inspect(engine)
    assert "memory_refresh_state" in inspector.get_table_names()
    columns = {c["name"] for c in inspector.get_columns("memory_refresh_state")}
    assert columns == {c.name for c in memory_refresh_state.columns}
    with engine.connect() as conn:
        assert conn.execute(select(conversation_messages.c.content)).scalar_one() == "synthetic"
        assert conn.execute(select(memory_refresh_state)).all() == []
    engine.dispose()
