# Personal assistant: architecture

Status: design, 2026-09-26. Nothing here is implemented unless stated. Decisions are in
`docs/adr/0001`–`0003`; work items are in [IMPLEMENTATION_SPEC.md](IMPLEMENTATION_SPEC.md).
Verified facts about the current code are marked **(current)**.

## 1. Current state (verified 2026-09-26)

- `/assistant` handler `app/handlers/assistant.py` and `AssistantService` implement named
  persona profiles (`assistant_profiles`: id, owner_id, name, persona, created_at). **(current)**
- Conversation history uses `MemoryService` under a negative memory key
  `-(10_000_000_000_000 + profile_id)`, so it never collides with contact user ids. **(current)**
- Replies go through `complete_text(..., purpose="assistant", contact_user_id=owner_id)`.
  The assistant has no facts, no long-term memory, no tasks, no tools. **(current)**
- `AssistantService` receives an injected `llm_service` (seam for ADR 0003). **(current)**
- Durable jobs: `BackgroundWorker` (leases, retries, dead-letter) is registered in
  `app/api/main.py`, i.e. in the API thread/event loop. Greetings run in the bot's
  `JobQueue` (`register_greeting_jobs`, `app/main.py`). **(current)**
- Storage is synchronous SQLAlchemy Core; tests use SQLite, prod PostgreSQL. **(current)**
- Alembic head: `99aabbccdde0`. **(current)**
- LLM providers: `ollama` and `openai` only; a global optional fallback. **(current)**
- Owner identity: `admin_user_ids` is a **set**, so several admins are possible; every
  assistant table and the heartbeat must be per-owner. **(current)**
- Timezone: `ProfileService.effective_timezone(user_id)` returns `timezone_override` or the
  configured default; there is no `user_profiles.timezone` column. **(current)**
- Routing: `messages.py` answers via the assistant only when an assistant profile is
  **active**; `voice.py` has no assistant routing at all. **(current)**
- Isolation of assistant history is by a negative memory-key convention only; no query
  filters negative ids and embedding statistics count `distinct user_id`; `AssistantService`
  imports the private `reply_service._sanitize_reply`. **(current)**
- `generation_runs` stores metadata only (tokens, latency, provider), not prompt text. **(current)**
- Mini App has `escHtml`; all task/memory text must go through it. **(current)**

## 2. Runtime topology

```
Bot process (python-telegram-bot, event loop A)
  handlers/  assistant.py, tasks.py (new), callbacks.py
  JobQueue   scheduled_greetings (hourly), assistant_heartbeat (60 s, new)
  services   AssistantService, TaskService, HeartbeatService, ActionExecutor ...

API thread (FastAPI/uvicorn, event loop B)
  admin_routes.py (Mini App), BackgroundWorker (durable jobs)

Shared: one database (sync SQLAlchemy). No loop-bound client is shared across A and B.
```

Rules:

1. **Anything that sends a Telegram message runs in loop A.** The heartbeat is therefore a
   `JobQueue` job, not a `BackgroundWorker` handler.
2. The API (Mini App) only writes state (create/edit/complete/snooze tasks, settings).
   The heartbeat sees changes on its next tick because the database is the source of truth.
3. Durable jobs are used for work that may be slow and retryable and does not send
   Telegram messages (re-embedding, bulk memory operations). Handlers registered in
   `app/api/main.py` use the API's own service graph.
4. Post-reply memory filtering in Phase 1 runs as an in-loop `asyncio.create_task` with
   exception logging; it must never delay the reply.
5. PTB scheduling options go through `job_kwargs` (for example
   `run_repeating(..., job_kwargs={"max_instances": 1, "coalesce": True})`); `[job-queue]`
   is already in `requirements.txt`, but keep the `job_queue is None` guard.
6. Contact drafts and the assistant may share one local model. Contact requests have
   priority: assistant LLM calls wait for a free slot (WI-2.4) and heartbeat never calls
   the model in the default configuration.
7. Tasks and reminders are **owner-level**, not profile-level: they work with no active
   assistant profile and from any owner direct message or command. `profile_id` is optional
   metadata. Isolation must become structural (a dedicated `scope` on assistant rows and
   embeddings, and statistics filtered to contacts) instead of a negative-key convention.

## 3. Modules (proposed)

| Module | Responsibility |
|---|---|
| `app/services/llm/factory.py` | `build_llm_provider(config, pillar)`; `anthropic_provider.py` |
| `app/services/assistant_context.py` | Typed context compilation for assistant prompts |
| `app/services/assistant_memory_service.py` | Facts: write filter, conflict resolution, decay, search |
| `app/services/assistant_history_service.py` | Semantic search/expand over assistant history |
| `app/services/assistant_directives_service.py` | Persona/purpose/goal/standing instruction CRUD |
| `app/services/assistant_task_service.py` | Task lifecycle, recurrence, snooze, time parsing |
| `app/services/assistant_actions.py` | Action dataclasses, risk classes, `ActionExecutor` |
| `app/services/assistant_heartbeat_service.py` | Tick pipeline, `Decider` protocol, `RuleDecider` |
| `app/jobs/assistant_jobs.py` | `register_assistant_jobs(application, config)` |
| `app/handlers/tasks.py` | `/task`, `/tasks`, task callbacks, NL capture confirmation |
| `app/database/repositories/assistant_*.py` | One repository per table |
| `app/api/admin_routes.py` (+ `app/web/index.html`) | Tasks, Activity, Assistant settings tabs |

Handlers and routes stay thin; behavior lives in services. Business/contact services are
not imported by assistant services except through the explicit signal interface (§7).

## 4. Data model (proposed; each change needs an Alembic revision + upgrade test)

Timestamps are ISO-8601 text with offset (UTC), consistent with existing tables.

`assistant_tasks`
- id PK; owner_id int (one of `admin_user_ids`); profile_id int null (optional metadata)
- title text (≤200); notes text null; origin_ref text null (for example a suggestion id)
- due_at text null; recurrence text null (`daily` | `weekdays` | `weekly:MON`…)
- status text: `open` | `done` | `snoozed` | `dropped`
- snoozed_until text null; next_check_at text null
- attempts int default 0; max_attempts int default 3; last_notified_at text null
- delivery_state text: `idle` | `sending` | `delivered` | `failed`; ignored_streak int default 0
- source text: `command` | `chat` | `voice` | `miniapp` | `proposal`
- created_at, updated_at, completed_at
- indexes: (owner_id, status, next_check_at), (owner_id, due_at)

`assistant_task_runs` (history, keeps series and statistics for recurring tasks)
- id PK; task_id; occurrence_due_at text; outcome: `done` | `snoozed` | `dropped` | `missed`;
  resolved_at text; notifications_sent int

`assistant_action_log`
- id PK; owner_id; run_id text (one per tick or chat turn); kind text (`heartbeat`|`chat`|`tool`)
- task_id int null; action_type text; payload text (JSON); rationale text
- outcome text: `executed` | `suppressed:<reason>` | `proposed` | `failed`; error text null
- created_at; index (owner_id, created_at)

`assistant_directives`
- id PK; profile_id; kind: `persona` | `purpose` | `goal` | `standing_instruction`
- content text (≤1000); active bool; created_at, updated_at

`assistant_memories` (Phase 1; Phase 0 decides whether to reuse `documents`/`rag`)
- id PK; profile_id; content text; category text null
- permanence: `permanent` | `transient`; source: `user_confirmed` | `observed` |
  `auto_captured` | `system`
- recall_count int; created_at; last_recalled_at
- embedding storage mirrors `conversation_message_embeddings` / `recall_index_meta`

Settings (existing `bot_settings` key/value, owner-tunable, defaults in code):
`assistant_heartbeat_enabled`=1, `assistant_quiet_hours`=`22:00-08:00` (owner timezone
from `ProfileService.effective_timezone(owner_id)`), `assistant_followup_interval_min`=30,
`assistant_followup_max_attempts`=3, `assistant_daily_notification_cap`=20,
`assistant_backoff_factor`=2, `assistant_pause_after_ignored`=3,
`assistant_paused_until` (empty), `assistant_monthly_budget_usd` (empty = no cloud spend
allowed beyond local), `assistant_autonomy_level`=0 (introduced in Phase 4),
`assistant_allow_contact_signals`=0. Keys are per owner (`<key>:<owner_id>`), as
`assistant_active:<owner_id>` already is. Secrets never live here.

## 5. Flows

### 5.1 Task capture
1. `/task add <when> <title>` — deterministic parse (`HH:MM`, `сегодня|завтра`, `через N мин|ч`,
   weekday names, ru/en). Confirmation echo with local-time due date.
2. Natural language in assistant chat — LLM structured extraction (`assistant_task_parse`)
   only when the deterministic parser cannot handle it. **Always** confirm with
   `[Создать] [Изменить] [Отмена]` buttons before writing (level-1 behavior).
3. Mini App form.

### 5.2 Heartbeat tick
```
JobQueue(60 s) → HeartbeatService.tick(now)        # loops over owners that have open tasks
  ctx      = collect(now): open/due/overdue tasks, counters, settings, quiet-hours flag
  decision = decider.decide(ctx)                     # RuleDecider, no LLM
  for action in decision.actions:
      ActionExecutor.execute(action, ctx)            # caps, quiet hours, autonomy, log
```
RuleDecider (v1):
- Task with `due_at <= now`, status open, `attempts == 0` → `NotifyOwner(kind="due")`.
- Task open/overdue, `now - last_notified_at >= followup_interval`, `attempts < max_attempts`
  → `NotifyOwner(kind="followup")`, escalating wording by attempt number.
- Snoozed task with `snoozed_until <= now` → status back to open, notify as due.
- `attempts >= max_attempts` → `NotifyOwner(kind="give_up")` once, then leave open with
  `next_check_at = null`; end-of-day digest lists such tasks and asks carry-over/drop.
- Recurring task completed → schedule next occurrence.
- Quiet hours: suppress and log `suppressed:quiet_hours`; notify after the window ends.
- Downtime storm: if more than 5 notifications are due in one tick, send one digest.

Delivery semantics (**at-least-once**, revised after review): the executor first takes a
short lease with a conditional `UPDATE ... SET delivery_state='sending', next_check_at=now+60s
WHERE id=? AND next_check_at IS old`; a lost race means skip. It then sends. On success it
sets `delivery_state='delivered'`, increments `attempts`, sets `last_notified_at` and the next
follow-up time. On failure (network, 429, blocked) it leaves `attempts` untouched, sets
`delivery_state='failed'` and retries with backoff (30 s, 2 min, 10 min, then the regular
follow-up interval); failures are logged as `failed` in the action log. A crash between send
and confirmation can produce one duplicate reminder, which is acceptable; a silently lost
reminder is not. The message text includes the task id so duplicates are recognizable.

Ignored notifications: when a notification gets no button press or reply, `ignored_streak`
grows and follow-up intervals are multiplied by `assistant_backoff_factor`. After
`assistant_pause_after_ignored` ignored notifications in a row the heartbeat pauses
follow-ups for that owner and sends one message ("paused, /resume to continue"). `/pause
<duration>` and `/resume` set `assistant_paused_until` manually (vacation, do-not-disturb);
due tasks are still listed in `/tasks` but not pushed.

### 5.3 Notification buttons
Inline buttons `task:done:<id>`, `task:snooze:<id>:<minutes>`, `task:drop:<id>`, routed by
`callback_router` (owner-only check). Callback handlers call `TaskService` and edit the message.

## 6. Decision seam and autonomy

```python
@dataclass(frozen=True)
class HeartbeatContext: now; owner_id; tz; settings; tasks; notifications_today; directives
class Action: NotifyOwner | CreateTask | UpdateTask | NoOp   # frozen dataclasses
@dataclass(frozen=True)
class Decision: actions: tuple[Action, ...]; rationale: str
class Decider(Protocol):
    async def decide(self, ctx: HeartbeatContext) -> Decision: ...
```
Scope note (revised after review): the first release (M1) ships `Action` types, the
executor and the log, but **not** the autonomy-level setting or risk-class policy; those are
added in Phase 4 together with the Consent Gate, when a second `Decider` or high-risk tools
actually exist. The seam (`Decider`, typed actions, one executor) stays.

Risk classes: `low` (notify owner, snooze, create task), `medium` (complete/drop a task,
edit notes), `high` (any external tool call). Executor policy by autonomy level:

| Level | low | medium | high |
|---|---|---|---|
| 0 rules | rule-produced only | rule-produced only | n/a |
| 1 propose | LLM proposes, owner confirms | owner confirms | Consent Gate |
| 2 act | executes | owner confirms | Consent Gate |

Phase 4 adds the Consent Gate (inline Yes/No, re-armed when a turn is tainted by an
attachment, URL or external fetch). Tools and MCP calls are `high` by default.

## 7. Privacy boundaries

- Assistant memory, tasks, directives and action log are keyed by owner/profile only.
- Contact-derived signals are produced by a dedicated read-only interface returning
  aggregate facts (counts, days-since-last-reply, next birthday), never message text.
  Disabled by default (`assistant_allow_contact_signals`) and refused when the assistant
  provider is non-local without explicit opt-in.
- **Commitment proposals** (the bridge between pillars): a contact-side service, which is
  already allowed to read the conversation, extracts promises from **owner-authored**
  messages only (`authored_by="owner"`, trusted by the product invariants), for example
  "I'll send it tomorrow". It creates a *proposal* for the owner (button "Create task"); the
  assistant only ever receives the approved task, with `origin_ref` pointing to the
  proposal. Contact-authored text is untrusted: it never creates tasks directly, and any
  task derived from it needs owner confirmation and a visible provenance tag.
- Logs and Activity tab never print message bodies of contacts.
- All task and memory text in the Mini App is rendered with `escHtml`; add a test or lint
  check for new `innerHTML` uses.
- Cloud spend: per-pillar usage is summed from `generation_runs` token counts and the
  configured price table; when `assistant_monthly_budget_usd` is reached the assistant falls
  back to the local model or refuses politely (WI-2.3).
- API keys only from environment; nothing secret in the database or Mini App.

## 8. Observability

- `assistant_action_log` powers the Mini App Activity tab (filter by kind/outcome).
- `/status` (owner) reports DB, provider reachability (per pillar), embedding model,
  worker queue stats (`BackgroundWorker.health()`), heartbeat last-tick time and counters.
- Heartbeat records last tick time in `bot_settings` (`assistant_heartbeat_last_tick`).
- LLM calls keep the existing generation trace with the new `purpose` values.

## 9. Testing strategy

- Pure unit tests for `RuleDecider` with a fixed clock (table-driven scenarios).
- `ActionExecutor` tests: caps, quiet hours, concurrent lease, failed-send retry with
  `attempts` unchanged, duplicate-at-most-once after a crash, logging; the autonomy policy
  matrix arrives in Phase 4.
- Heartbeat tests: per-owner loop, backoff/auto-pause/`/pause`, no push while paused.
- Isolation tests: assistant rows never appear in contact statistics or recall queries.
- Eval sets for task parsing and memory filter (WI-1.6), runnable offline.
- Time parser tests (ru/en, DST-safe using owner timezone).
- Repository tests on SQLite; migration upgrade test from head `99aabbccdde0` with
  representative rows (`tests/test_migrations.py` pattern).
- Handler tests with fake bot for buttons/callbacks (owner-only enforcement).
- Provider tests: inheritance, isolation (assistant provider change does not alter
  contact provider), anthropic and OpenAI-compatible request shapes.
- Contact-facing changes (Phase 1 fact dedup) run the Eval Lab gate
  (`docs/EVAL_LAB_AGENT_RUNBOOK.md`); a fixture run alone does not prove live quality.
- All fixtures synthetic; placeholder ids such as `100000001`.
