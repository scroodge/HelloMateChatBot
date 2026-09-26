---
name: fastapi-python
description: Develop HelloMate FastAPI endpoints and Mini App API integration using its existing service and synchronous SQLAlchemy architecture. Use for app/api changes, authentication, request validation, and API lifecycle work.
---

# HelloMate FastAPI

Read `AGENTS.md` and the relevant row in `docs/agents/project-map.md` from the
repository root. This is a local adaptation for HelloMate, not a generic stack template.

## Follow the actual composition

`app/api/main.py:create_api_app` constructs services and injects them into router
factories. `app/main.py` composes Telegram services separately. Update both when a
shared service's constructor or behavior changes, while respecting their different
feature wiring. The API runs in a separate thread from Telegram.

Keep endpoint adapters thin and put domain behavior in `app/services/`. Preserve
existing service classes and repository protocols. Use typed request models for
input validation and explicit HTTP errors for expected invalid requests.

Repositories use synchronous SQLAlchemy Core and the thread-safe engine owned by
`Database`. Do not introduce asyncpg, ORM sessions, Redis, or a second persistence
stack for a routine route change. Await existing network operations; when actual
blocking work requires offloading, keep the unit of work and connection lifetime
together. Never pass loop-bound HTTP clients/tasks between Telegram and API loops.

## Authentication and data boundaries

Inspect `_get_admin_user_id` in `app/api/admin_routes.py` and validation in
`app/api/auth.py`. Reuse the admin dependency for admin routes. Keep the explicit
`MINI_APP_DEV` bypass confined to local development; do not weaken production auth
to make a test or browser preview pass. Test invalid initData and non-admin callers
when changing authentication or access to contact data.

Use synthetic contacts and fake external clients in tests. Do not expose provider
credentials or private prompts in JSON responses, traces, errors, or logs. Candidate
credentials are resolved server-side; inspect the candidate service before adding
provider fields to API models.

## Lifecycle and Mini App

Use the existing lifespan for startup/shutdown of API-owned workers and clients.
Durable jobs live in the database and must retain lease, retry and terminal-state
handling. Match enqueue job types to registered handlers.

The UI is `app/web/index.html` with inline JavaScript and no build step. Keep its
request/response contracts and translation handling aligned with route changes.
Verify edited script syntax with `node --check` on extracted scripts and inspect
the affected UI flow when possible.

Run focused `tests/test_api_auth.py`, `tests/test_admin_roster.py`, and relevant
service tests, then applicable checks from AGENTS. For reply/context/provider or
safety changes, use `hellomate-replies`; for schema changes, use
`hellomate-migrations`. Do not start the bot or live candidate jobs merely to test
an endpoint: those can send Telegram traffic or invoke configured models.
