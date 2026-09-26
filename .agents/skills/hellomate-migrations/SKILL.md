---
name: hellomate-migrations
description: Change HelloMate SQLAlchemy Core schema and Alembic migrations with SQLite and PostgreSQL compatibility. Use for table, column, index, constraint, or persisted-data changes and startup migration failures.
---

# HelloMate schema changes

Read `AGENTS.md`, `app/database/db.py`, `app/database/schema.py` and
`alembic/env.py` from the repository root. Use the existing repository layer;
this project does not use an ORM session or async database driver.

## Understand provisioning first

`Database._provision_schema` builds current metadata and stamps head when no
revision is present. For a stamped database it runs upgrades. Consequently a
fresh `Database` test can pass while a deployed database cannot upgrade.
An unversioned existing database also follows the no-revision branch: do not
assume opening it replays historical migrations or repairs missing columns.

## Make and verify a revision

1. Inspect the current Alembic head with `.venv/bin/python -m alembic heads`
   and the relevant revisions. Set `down_revision` to the actual current head;
   never copy a revision ID from an old handoff. Do not create a second head
   inadvertently or rewrite an already shipped migration.
2. Update `schema.py`, add a revision under `alembic/versions/`, and adjust the
   affected repository/model. Preserve SQLite and PostgreSQL behavior, including
   defaults, nullability, indexes and existing rows. Use `batch_alter_table` for
   SQLite alterations that require table recreation. Consult available Postgres
   schema guidance when changing database objects.
3. Test a fresh temporary SQLite database, plus an upgrade from the preceding
   schema containing representative rows. Use Alembic to build that old schema
   in a temporary database, insert the old-shaped rows, and upgrade to head.
   Merely stamping current `create_all` metadata at the previous revision does
   not reproduce the previous schema. Verify retained data and new behavior.
4. Run `tests/test_migrations.py`, `tests/test_repositories.py` and affected
   feature tests. Existing fresh-schema checks alone are insufficient. If a
   change relies on PostgreSQL-specific behavior, verify it with a disposable
   test database when available; otherwise report the unverified backend.

Explicitly set the temporary database URL in test configuration; the CLI can
read `DATABASE_URL`/`DATABASE_PATH`. Never let a migration test use a real local
or production database. Authoring a migration does not authorize deployment or
a destructive data migration. Report schema effects, upgrade coverage and any
rollback limitations in the handoff.
