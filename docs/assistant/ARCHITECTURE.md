# Personal assistant: architecture

Status: design, 2026-09-26. Nothing here is implemented unless stated. Decisions are in
`docs/adr/0001`–`0004`; work items are in [IMPLEMENTATION_SPEC.md](IMPLEMENTATION_SPEC.md).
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
- Storage is synchronous SQLAlchemy Core. **Production runs SQLite** (verified by a read-only
  check on 2026-09-26: no `DATABASE_URL` set in the container, a single `hellomate.db` file with
  WAL side files, Alembic revision equal to the repo head `99aabbccdde0`, deployed commit equal
  to the repo HEAD). Tests use SQLite too. PostgreSQL is supported by the code but not used in
  production and has no tests. **(current)**
- SQLite in production: the bot loop, the API thread and `BackgroundWorker` write to one file.
  `db.py` sets only `check_same_thread=False` and never sets a journal mode or busy timeout: WAL
  is a persistent property of the existing production file, a fresh database uses the default
  rollback journal, and Python's default 5 s busy timeout applies. Heartbeat transactions must
  be short and single-statement, and the executor treats `database is locked` as a retryable
  failure (like a failed send). **(current)**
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
- Timestamps in existing tables are **not UTC**: local offset (`datetime.now().astimezone()`)
  or naive `datetime.now().isoformat()`. New assistant tables use a different, fixed UTC
  format (see §4) and are never compared with existing columns. **(current)**
- `AssistantService.enabled` equals `config.ai_replies_enabled` (default false). Tasks and
  the heartbeat must not depend on that flag. **(current)**
- `voice.py` returns early on `reply_mode == "off"` **before** transcription (the owner's
  direct chat resolves its reply mode like a contact, so a global `off` silently drops owner
  voice), has no `is_business_update` guard, and records the transcript into `memory_service`
  and creates the Suggest Inbox draft immediately after transcription; owner routing has to run
  before the `off` return and before those two steps. Its `reply_mode = "auto"` fallback (used only when the settings service
  is missing) is inconsistent with the drafts-only invariant. **(current)**
- The API thread and `BackgroundWorker` start only when `MINI_APP_URL` or `MINI_APP_DEV` is
  set (`app/main.py`). **(current)**
- Both LLM providers apply contact-specific stop sequences (`"\nКонтакт:"`, `"\nReply:"`
  …) to every call, assistant calls included (the OpenAI provider skips them only for models
  that use `max_completion_tokens`, such as the gpt-5 family); the OpenAI provider posts to
  `{base_url}/v1/chat/completions` (OpenRouter base URL: `https://openrouter.ai/api`). **(current)**
- All existing `user_id` columns are `Integer` (int4 on PostgreSQL) while the assistant
  memory key is `-(10_000_000_000_000 + profile_id)`. That works on SQLite (production) and
  would overflow on PostgreSQL, and so do real Telegram user ids above 2^31 (some production
  ids exceed it): a PostgreSQL move needs a BigInteger migration of every id column and a
  structural replacement of the negative-key convention. SQL stays portable and new tables use
  `BigInteger` for Telegram ids (surrogate `id` primary keys stay `Integer`: a BigInteger primary
  key does not autoincrement on SQLite). **(current)**
- The admin API `PUT /admin/settings/{key}` writes any `bot_settings` key for any admin with no
  validation, and `GET /admin/settings` returns every key, including other owners' assistant
  state. Assistant state must therefore be parsed defensively, and WI-3.6 must whitelist keys and
  scope them to the caller. **(current)**
- No test exercises `alembic upgrade`; `tests/test_migrations.py` only checks `create_all`. **(current)**
- Semantic recall stores float32 blobs (dimension 1,024, 4 KB each) in
  `conversation_message_embeddings`, loads all vectors of one contact and scores them with a
  pure-Python cosine on the event-loop thread (no numpy, no vector index). Measured 2026-09-26:
  about 0.12 s per 1,000 vectors; the largest production contact has about 3,000. **(current)**
- Production scale on 2026-09-26 (read-only counts): about 21,800 messages since mid-June
  (~150 per day), 6,700 embeddings, database file about 57 MB. **(current)**
- `effective_timezone` returns an unvalidated string and nothing in `app/` sets
  `timezone_override`; a bad value would raise inside a tick, so validate with a fallback. **(current)**
- `OllamaProvider.transcribe` posts to `{base_url}/api/transcribe`; availability of that
  endpoint in the target environment is **unverified** (voice dependency, WI-3.9). **(current)**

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
5. Scheduling: register the heartbeat with `run_repeating(interval=60, first=10,
   job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 30})`.
   APScheduler already defaults to coalesce and one instance; set them explicitly so the
   behavior does not depend on defaults. The job is in memory: after a restart the first
   tick runs 10 s after startup and catches up from the database. `[job-queue]` is in
   `requirements.txt`; keep the `job_queue is None` guard.
6. Contact drafts and the assistant may share one local model. Contact requests have
   priority: assistant LLM calls wait for a free slot (WI-2.4) and heartbeat never calls
   the model in the default configuration.
7. Tasks and reminders are **owner-level**, not profile-level: they work with no active
   assistant profile and from commands, or from an owner text or voice message that starts
   with a task trigger phrase (routing decision, WI-3.3: the trigger check runs before the
   assistant and contact routing and does not depend on `ai_replies_enabled`). `profile_id` is optional
   metadata. Isolation must become structural (a dedicated `scope` on assistant rows and
   embeddings, and statistics filtered to contacts) instead of a negative-key convention.

## 3. Modules (proposed)

| Module | Responsibility |
|---|---|
| `app/services/llm/factory.py` | `build_llm_provider(config, pillar)`; `anthropic_provider.py` |
| `app/services/assistant_context.py` | Typed context compilation for assistant prompts |
| `app/services/assistant_memory_service.py` | Facts: write filter, conflict resolution, decay, search |
| `app/services/assistant_history_service.py` | Semantic search/expand over assistant history |
| `app/services/web_search_service.py` | Web-search grounding for a direct owner lookup (WI-3.16, ADR 0006); HTTP client to a self-hosted SearXNG |
| `app/services/assistant_directive_service.py` | Standing instructions per profile (WI-3.7) |
| `app/services/assistant_data_service.py` | Export and full wipe of one owner's assistant data (WI-3.10) |
| `app/services/assistant_retention_service.py` | Prunes the action log and task-run history past a configurable age (WI-3.10, WI-3.12) |
| `app/services/assistant_reembed_service.py` | Resumable re-embed of recall/assistant vectors after the model changes (WI-2.2); durable-job handler in `app/api/main.py`, triggered by `/repair reembed` |
| `app/services/budget_guard_service.py` | Per-pillar cloud LLM monthly token usage from `generation_runs`, and a non-blocking over-budget notice (WI-2.3); surfaced in `/status` |
| `app/services/commitment_extractor.py` | Bridge between pillars: promises in owner-authored contact messages become `task_commitment` proposals (WI-3.8), off by default |
| `app/services/local_model_priority.py` | Contact replies never wait behind the assistant on a shared local model (WI-2.4); wired into `LLMService.complete()` |
| `app/services/assistant_directives_service.py` | Persona/purpose/goal/standing instruction CRUD |
| `app/services/assistant_task_service.py` | `TaskService`: lifecycle, recurrence, snooze, timezone handling, in-memory task drafts; logs a "done" run per recurring occurrence (WI-3.12, `assistant_task_runs`) |
| `app/services/assistant_time_grammar.py` | Pure ru/en time grammar and guarded `dateparser` fallback (ADR 0004) |
| `app/services/assistant_settings.py` | `AssistantSettings`: typed, defensive per-owner accessor over `bot_settings` (`<key>:<owner_id>`, defaults, parsing) and the injectable `Clock` |
| `app/services/assistant_actions.py` | Action dataclasses, risk classes, `ActionExecutor` |
| `app/services/assistant_heartbeat_service.py` | Tick pipeline, `Decider` protocol, `RuleDecider` |
| `app/jobs/assistant_jobs.py` | `register_assistant_jobs(application, config)` |
| `app/jobs/budget_jobs.py` | `register_budget_jobs(application)`; daily `check_budget` tick (WI-2.3) |
| `app/handlers/tasks.py` | `/task`, `/tasks`, task callbacks, NL capture confirmation |
| `app/database/repositories/assistant_*.py` | One repository per table |
| `app/api/admin_routes.py` (+ `app/web/index.html`) | Tasks, Activity, Assistant settings tabs |

Handlers and routes stay thin; behavior lives in services. Business/contact services are
not imported by assistant services except through the explicit signal interface (§7).

## 4. Data model (proposed; each change needs an Alembic revision + upgrade test)

Timestamps in the new assistant tables are UTC text in one fixed format,
`YYYY-MM-DDTHH:MM:SS+00:00` (second precision, produced by one `utc_iso()` helper), so
string comparison equals chronological comparison on SQLite and PostgreSQL. Existing tables
use local offsets or naive values: never compare across them. Columns that hold Telegram
user ids (`owner_id`) are `BigInteger`.

`assistant_tasks`
- id INTEGER PK autoincrement; owner_id BIGINT (one of `admin_user_ids`); profile_id int null (optional metadata)
- title text (≤200); notes text null; origin_ref text null (for example a suggestion id)
- due_at text null (UTC; null = untimed task, never pushed); recurrence text null
  (`daily` | `weekdays` | `weekly:MON`…); a date-only task gets `assistant_default_time` (09:00)
- status text: `open` | `done` | `dropped` (a snooze is `open` with a later `next_check_at`)
- next_check_at text null: **the only scheduling field**. Written by `TaskService` (create,
  snooze, done-recurring, roll-forward) and by the executor (after each send, failure or
  deferral); null = never selected (untimed, done, dropped, gave up)
- attempts int default 0 (confirmed sends in the current cycle); max_attempts int null
  (null = setting `assistant_followup_max_attempts`); failure_count int default 0
  (consecutive failed sends); last_notified_at text null; gave_up_at text null;
  lease_until text null; lease_token text null (random 8 hex characters per lease). `max_attempts`
  is at least 1; 1 means a single message worded as the last reminder
- source text: `command` | `chat` | `voice` | `miniapp` | `proposal`
- created_at, updated_at, completed_at
- indexes: (owner_id, status, next_check_at), (owner_id, due_at)

`assistant_task_runs` (history for recurring tasks; created by WI-3.12, **not part of M1**,
and never written by WI-3.1)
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
`assistant_default_time`=`09:00`, `assistant_digest_time`=`20:00`,
`assistant_task_triggers_enabled`=1, `assistant_paused_until` (empty),
`assistant_auto_paused` (0/1), `assistant_blocked` (0/1, set on `Forbidden`),
`assistant_quiet_hours_allow_due`=0 (0 = explicit-time reminders inside quiet hours are
deferred to the end of the window), `assistant_last_deferral` (window end already logged),
`assistant_ignored_streak` (int), `assistant_last_digest_date` (local date), `assistant_monthly_budget_usd` (empty = no cloud spend
allowed beyond local), `assistant_autonomy_level`=0 (introduced in Phase 4),
`assistant_allow_contact_signals`=0. Keys are per owner (`<key>:<owner_id>`), as
`assistant_active:<owner_id>` already is. Secrets never live here.

## 5. Flows

### 5.1 Task capture
1. `/task add <when> <title>`, and trigger phrases at the start of an owner text or voice
   message (`напомни`, `напомнить`, `remind me`, `задача:`, `task:`). Own grammar first, guarded
   fallback per ADR 0004; reference cases in [DATE_CASES.md](DATE_CASES.md). The trigger check
   runs before assistant and contact routing, works with or without an active profile, and is
   gated by `assistant_task_triggers_enabled`, not by `ai_replies_enabled`.
2. Every parse is shown as a draft: resolved local date, weekday, time and title with buttons
   `[Создать] [Изменить] [Отмена]` (`task:ok:<draft_id>`, `task:edit:<draft_id>`,
   `task:no:<draft_id>`; `draft_id` is 8 hex characters, callback data stays under 64 bytes).
   Drafts live in memory (10 min TTL, at most 20 per owner), so a restart expires them
   ("draft expired, send it again"). "Изменить" asks for corrected text and the owner's next
   message within 5 minutes replaces the draft.
3. LLM extraction (`assistant_task_parse`, WI-3.3b, done) for free-form phrases without a trigger, only inside an **active** assistant chat: a cheap pre-filter (a time the grammar reads, or an intent cue) decides whether the model is asked; the model returns `{is_task, title, when}` and never computes dates (`when` must occur verbatim in the message); the grammar resolves the time and the same confirmation follows.
4. Pending input: every "ask" outcome (R5 "ночью", R6, R7 "когда?", empty title) and the
   "Изменить" flow keep a `PendingInput {owner_id, kind: ask_when|ask_title|edit_draft,
   draft_id, expires_at (5 min)}` in memory (`bot_data`). It is checked **first** for owner text
   and voice in `messages.py` and `voice.py` (after the admin check, before trigger detection
   and before assistant/contact routing): the next owner message is consumed by task capture;
   `/cancel` clears it; a restart drops it ("expired, send it again").
5. Mini App form.

### 5.2 Heartbeat tick and task state machine (authoritative)
```
JobQueue(60 s) → HeartbeatService.tick(now)
  owners   = admin_user_ids ∩ owners having an open task with next_check_at <= now
  per owner: ctx = collect(now) → decision = decider.decide(ctx) → executor.execute(action, ctx)
```
Selection (the only rule): `status='open' AND next_check_at IS NOT NULL AND next_check_at <= now
AND (lease_until IS NULL OR lease_until <= now)`. The decider chooses *what* to send from
`attempts`, `due_at` and `gave_up_at`; it never selects tasks.

| Event | Effect (updates are conditional on `status='open'`) |
|---|---|
| create | `due_at` given → `next_check_at = due_at`; untimed → `next_check_at = NULL` |
| edit `due_at` (`/task edit`, Mini App) | `due_at = next_check_at = new`, `attempts=0, failure_count=0, gave_up_at=NULL`, lease cleared; only for `status='open'`; reopening a done or dropped task is not supported in M1 |
| owner paused (manual or auto) | owner skipped; nothing leased, nothing logged per task |
| quiet hours or daily cap reached | no lease; one batch UPDATE moves `next_check_at` to the end of the window (or next local midnight) **skipping currently leased rows**; **one** log row per owner and window (`deferred:quiet_hours` / `deferred:cap`, with the count), deduplicated through `assistant_last_deferral:<owner>` = the window end; nothing is dropped. Explicit-time reminders inside quiet hours are deferred too unless `assistant_quiet_hours_allow_due=1` |
| lease | `UPDATE … SET lease_until=now+120s, lease_token=<random 8 hex> WHERE id=? AND status='open' AND next_check_at=<value read this tick> AND (lease_until IS NULL OR lease_until<=now)`; rowcount 0 → skip; a locked database → skip and change nothing |
| send ok | `UPDATE … WHERE id=? AND status='open' AND lease_token=<mine>`: `attempts+=1, failure_count=0, last_notified_at=now, lease_until=NULL, lease_token=NULL`; if `attempts < max_attempts`: `next_check_at = now + interval × factor^min(streak,3)`; else `gave_up_at=now` and `next_check_at = NULL` for a non-recurring task or **the next occurrence** for a recurring one (the last message says "last reminder"; the task stays open and appears in the digest). 0 rows matched (the owner acted, or the lease was lost) → nothing changes. A locked database → retry this confirmation up to 3 times, 200 ms apart, each in its own short transaction; if it still fails, log `failed:confirm` and let the lease expire (one duplicate at worst); never treat it as a failed send |
| send failed: `RetryAfter(n)` | same token condition: `failure_count+=1, next_check_at=now+n+1s, lease_until=NULL, lease_token=NULL`; `attempts` unchanged |
| send failed: network/timeout | same token condition: `failure_count+=1, next_check_at=now+[30s,2m,10m,30m][min(failure_count,4)-1], lease cleared`; `attempts` unchanged |
| send failed: `Forbidden` (bot blocked) | set `assistant_blocked:<owner>=1` (separate from the pauses), clear the lease, log `failed:forbidden` once per blocked period; no further sends to this owner except one probe every 6 h; **any** inbound update from the owner (message, command, callback, `/start`) clears the flag; the "paused" notice is not attempted while blocked; `attempts` unchanged |
| send failed: `BadRequest` | same token condition: `failure_count+=1`, lease cleared, retry after the follow-up interval; at 5 failures `next_check_at=NULL` and log `failed:giving_up` |
| storm: more than 5 due for one owner in one tick | one digest message (`NotifyOwner(kind="digest")`, counts as **one** notification against the cap) lists up to 10 tasks and "and N more — /tasks"; every task counted in it (not only the shown ones) gets the send-ok update under its own lease, so the next tick does not repeat the digest |
| crash after send, before confirmation | the lease expires after 120 s, the task is selected again: at most **one** duplicate per crash (the text carries the task id) |
| button Done, non-recurring | `status='done', completed_at=now, next_check_at=NULL`, lease cleared |
| button Done, recurring | next occurrence after `max(now, due_at)` in the owner's zone → `due_at = next_check_at = that`, `attempts=0, failure_count=0, gave_up_at=NULL`, lease cleared (M1 does not record the skipped occurrence and leaves `completed_at` empty; WI-3.12 adds runs) |
| button Snooze N | `next_check_at=now+N, attempts=0, failure_count=0, gave_up_at=NULL`, lease cleared |
| button Drop | `status='dropped', next_check_at=NULL`, lease cleared |
| recurring task that gave up, when its next occurrence comes | the task is selectable again because give-up set `next_check_at` to that occurrence; `RuleDecider` sees `gave_up_at` set and emits `UpdateTask(roll_forward)`: `due_at = next_check_at = that occurrence, attempts=0, failure_count=0, gave_up_at=NULL`; the old occurrence counts as missed |

Every callback and edit update clears `lease_until` and `lease_token` and requires
`status='open' AND owner_id = caller`. Because the in-flight send's confirmation requires its
own `lease_token`, a snooze (or a recurring Done) pressed during a send is never overwritten
by the send-ok update: it matches 0 rows and is discarded. A callback whose update matches 0
rows answers "already changed". Wording by attempt: 1 → due; 2 … max−1 → follow-up with
escalating text; max → "last reminder".
`RuleDecider` (v1) maps a selected task to `NotifyOwner(kind=due|followup|last)` by
`attempts`, or to `UpdateTask(roll_forward)`, or `NoOp`. It calls no model. Quiet hours, caps,
pauses and leases are the executor's job, not the decider's.

Delivery is **at-least-once**: lease → send (timeout 10 s, shorter than the 120 s lease) →
confirm. Failures never consume attempts. A rare duplicate is acceptable; a silently lost
reminder is not.

Ignored notifications (owner-level state in `bot_settings`): `assistant_ignored_streak` counts
confirmed follow-up sends (attempt ≥ 2) since the owner last interacted. **Any** task button
press or task command resets it to 0 and clears auto-pause. The follow-up interval is
`assistant_followup_interval_min × assistant_backoff_factor^min(streak,3)`. When the streak
reaches `assistant_pause_after_ignored`, auto-pause is set and one message is sent ("paused;
any /task command or /resume continues"). `/pause <N>m|<N>h|<N>d|until HH:MM` (max 30 days)
sets `assistant_paused_until`; `/resume` clears both pauses and answers with a digest of
due and overdue tasks. `/tasks` always lists everything.

End-of-day digest (WI-3.14): a separate owner selector runs each tick (gave-up tasks have
`next_check_at` NULL, so those owners are not in the tick's owner set): owners where local time
is `>= assistant_digest_time` (20:00), `assistant_last_digest_date` is not today, the owner is
neither paused nor blocked, and there are gave-up tasks or open tasks overdue by more than one
local day (tasks still being followed up are not "overdue" here, so nobody is nudged twice).
One message with up to 10 tasks and buttons Done / Tomorrow (snooze to the next day's default
time) / Drop; it counts as one notification against the cap; `assistant_last_digest_date` is
written **after** a confirmed send (a failed send is retried on the next tick).

Day boundaries and quiet hours use the owner's zone from `ProfileService.effective_timezone`,
validated with `ZoneInfo`; an invalid value falls back to the configured default and is logged
once. `notifications_today` = executed `NotifyOwner` rows in the action log since local midnight.

Logging: NoOp ticks are not logged. Logged events are `executed`, `deferred:*`, `suppressed:*`
and `failed:*`, one row per event (deferrals aggregated). Each tick writes
`assistant_heartbeat_last_tick` and simple counters. The `run_id` is a uuid4 hex per tick.

Concurrency and time rules for SQLite: never SELECT and UPDATE in one transaction (in WAL mode
a read transaction that upgrades to a write can fail immediately with SQLITE_BUSY): read, then
write with a conditional UPDATE in a separate short transaction (`BEGIN IMMEDIATE`, WI-2.5).
Synchronous database calls block the bot loop up to the busy timeout, so keep them short. Wall
clock arithmetic across DST (quiet-hours ends, "next day at 09:00", the digest time) goes
through one helper that converts local wall time with `zoneinfo`; do not add a `timedelta` to an
aware local datetime. A clock that jumps backwards makes leases and `next_check_at` look far in
the future and delays affected tasks by the size of the jump (documented, not corrected).

### 5.3 Notification buttons
Inline buttons `task:done:<id>`, `task:snooze:<id>:<minutes>`, `task:drop:<id>`, routed by
`callback_router`. The handler checks `query.from_user.id` against `admin_user_ids` **and**
`task.owner_id == caller` (a modified client can send arbitrary callback data), answers with
`query.answer(...)` and edits the message; it must not use `require_admin`, which replies
through `effective_message`.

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
- **Commitment proposals** (the bridge between pillars, WI-3.8, done 2026-09-28): a
  contact-side service (`app/services/commitment_extractor.py`), which is already allowed to
  read the conversation, extracts promises from **owner-authored** messages only
  (`authored_by="owner"`, trusted by the product invariants), for example "I'll send it
  tomorrow". Off by default (`assistant_commitment_extraction_enabled`, per owner). It creates
  a `task_commitment` proposal for the owner (Mini App: Подтвердить/Отклонить); the assistant
  only ever receives the approved task, `source="proposal"`, `origin_ref` pointing to the
  proposal. Contact-authored text is untrusted: it never creates tasks directly, and any task
  derived from it needs owner confirmation and a visible provenance tag. Not built: the
  separate read-only "contact-derived signals" interface (aggregate facts like days-since-last-
  reply feeding the assistant's own context, with a provider-locality guard) and optional nudge
  drafts to the Suggest Inbox — both scoped out of the initial pass, tracked as a fast-follow.
- Logs and Activity tab never print message bodies of contacts.
- All task and memory text in the Mini App is rendered with `escHtml`; add a test or lint
  check for new `innerHTML` uses.
- Cloud spend (WI-2.3, done 2026-09-28): per-pillar monthly **token** usage (not a dollar price
  table) is summed from `generation_runs`, cloud providers only (local Ollama is free and never
  counted). `/status` shows usage per pillar; crossing a configured `bot_settings` cap
  (`contacts_monthly_token_budget` / `assistant_monthly_token_budget`, unset = unlimited) sends
  the owner one notice a month — it does not refuse the call or force a fallback, so a
  miscalibrated cap can never silently stop the bot replying. See `budget_guard_service.py`.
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
  `attempts` unchanged, at most one duplicate per crash, logging; the autonomy policy
  matrix arrives in Phase 4.
- Heartbeat tests: per-owner loop, backoff/auto-pause/`/pause`, no push while paused.
- Isolation tests: assistant rows never appear in contact statistics or recall queries.
- Eval sets for task parsing and memory filter (WI-1.6), runnable offline.
- Time parser tests (ru/en, DST-safe using owner timezone).
- Repository tests on SQLite. Migration upgrade test (no such test exists yet; the first WI
  with a migration creates the helper `tests/test_migration_upgrade.py`). **Do not run
  `alembic upgrade` from an empty database**: the baseline revision is a no-op and
  `f7679ac2f520` alters `user_settings`, so an empty database fails. Working recipe: in a
  temporary SQLite file run `metadata.create_all`, drop the tables (and columns, via batch
  operations if needed) that the revision under test adds, `alembic stamp <previous head>`
  (`99aabbccdde0` for the first assistant migration), insert representative rows into existing
  tables with SQLAlchemy Core, run `alembic upgrade head`, assert the new tables/columns exist and
  the old rows are intact. `script_location` is relative, so run from the repository root (or set
  an absolute path in the test's `Config`); check `alembic/env.py` for how the URL is supplied.
- Handler tests with fake bot for buttons/callbacks (owner-only enforcement).
- Provider tests: inheritance, isolation (assistant provider change does not alter
  contact provider), anthropic and OpenAI-compatible request shapes.
- Contact-facing changes (Phase 1 fact dedup) run the Eval Lab gate
  (`docs/EVAL_LAB_AGENT_RUNBOOK.md`); a fixture run alone does not prove live quality.
- All fixtures synthetic; placeholder ids such as `100000001`.
