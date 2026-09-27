# Personal assistant: implementation spec

Status: proposal, 2026-09-26. Read [ARCHITECTURE.md](ARCHITECTURE.md), ADRs
`0001`–`0004` and [DATE_CASES.md](DATE_CASES.md) first. Each work item (WI) is sized for one PR and can become one GitHub
issue (`docs/agents/issue-tracker.md`, label `ready-for-agent` once accepted).

Common definition of done for every WI:

- Behavior lives in services; handlers/routes stay thin.
- User-facing strings added to **both** `app/i18n/locales/ru.json` and `en.json`.
- Schema change → Alembic revision chained to the current head (`99aabbccdde0` at the
  time of writing; re-check with `.venv/bin/python -m alembic heads`) + upgrade test
  from the previous schema with representative rows (recipe in ARCHITECTURE §9); SQLite
  batch ops; portable SQL; `BigInteger` Telegram ids and the UTC text format of ARCHITECTURE §4.
- Tests: `.venv/bin/python -m pytest` (focused tests first); `ruff check` and `black --check`
  on the changed files, and on the whole tree before handoff (CI runs both on `.`).
- Mini App edits: `node --check` on the extracted inline script; check the UI flow.
- Synthetic fixtures only; placeholder ids like `100000001`; no secrets or real infra in the repo.
- Contact-facing changes: Eval Lab gate (`docs/EVAL_LAB_AGENT_RUNBOOK.md`).

Progress is tracked in [BACKLOG.md](BACKLOG.md); borrowed designs and their evidence are
in [BORROWED_SOLUTIONS.md](BORROWED_SOLUTIONS.md). Before starting a WI read the backlog
and agentmemory; after any state change update both (rules in the backlog).

Dependency order: the `Depends` column of BACKLOG.md is authoritative. WI-3.1 has no
dependencies and can start at once; WI-1.1 needs WI-0.2; P1 and P2 run in parallel.
The first shippable milestone is **M1 (trimmed after two reviews on 2026-09-26)**: WI-0.1a,
WI-0.2, WI-2.5, WI-3.1 … WI-3.5, WI-3.11 and WI-3.14 (voice, WI-3.9, is deferred: the owner uses
Telegram's own voice-to-text and no transcription model is planned): local model, reminders with reliable follow-up. M1 makes **no LLM call** at all, so
WI-1.1 (provider settings) moved to M2. M1 deliberately has no memory, no LLM extraction of
tasks, no autonomy levels and no risk classes; those come when they have a user.

---

## Phase 0 — Baseline and docs

### WI-0.1a Baseline facts for M1 (short form)
Write `docs/assistant/BASELINE.md` sections A–E with file:line references, each verified in code:
- A. Isolation audit: every query or statistic over `conversation_messages`,
  `conversation_message_embeddings`, `events` and the admin roster that would include the
  assistant's negative keys (already known: `memory.py` counts `distinct user_id`).
- B. Time facts: timestamp formats per table; `effective_timezone` behavior and validation.
- C. Routing facts: order of checks in `messages.py`, `voice.py`, `callbacks.py`; the exact
  place for the task-trigger check (before assistant/contact routing, before
  `record_user_message` in `voice.py`).
- D. Database backend: **resolved on 2026-09-26 by a read-only check: production runs SQLite**
  (no infrastructure details in the repo). Remaining: document the SQLite settings actually in
  effect (journal mode, busy timeout); setting WAL and a busy timeout explicitly on every
  connection is implemented by **WI-2.5**; note the int4 implication for PostgreSQL.
- E. Voice: whether the configured provider's transcription endpoint exists in the target
  environment (Ollama `/api/transcribe` is unverified).
Acceptance: A–E complete with references; open questions for the owner listed. No code change.

### WI-0.1b Full gap table (M2, before WI-1.3)
Read `memory_service`, `contact_facts_service`, `summary_service`, `recall_service`,
`rag_service`, and the assistant-like features (greeting rules/jobs, mood entries, `/remember`
notes, weather). For each borrowed idea (write-time memory filter, similarity conflict
resolution, permanent/transient facts, history search, re-embed command, diagnostics) mark
**exists / partial / missing** with file references. Propose structural isolation of assistant
rows (a dedicated scope column; statistics filtered to contacts) and add a work item for it.
Decide whether assistant memory reuses `documents`/`rag_service` or gets `assistant_memories`.
Acceptance: table complete, decisions recorded as ADR 0005 (ADR 0004 is date parsing).

### WI-0.2 Provider compatibility check
Already established by reading the code: `OpenAIProvider` posts to
`{base_url}/v1/chat/completions`, so the OpenRouter base URL is `https://openrouter.ai/api`
(confirm with a live call only with the owner's authorization). Remaining work: record this
in BASELINE.md; add a provider test that mocks `httpx.AsyncClient` (`ResilientHttpClient` has
no transport injection) and asserts URL and headers. The check that contact-specific stop
sequences (`_STOP`) are not sent on assistant calls belongs to WI-1.1 (it can only pass after
that change). Acceptance: documented base URL and a passing test.

### WI-0.3 Baseline runs
Run the full test suite and the Eval Lab fixture run; record pre-existing failures.
Acceptance: results in BASELINE.md, no code change.

### WI-0.4 Attribution decision
Only if Syne code or prompt text will be copied (BORROWED_SOLUTIONS §1, §5): check the
HelloMate repository license, add a `NOTICE` entry and file headers as Apache-2.0 requires,
and log each copy. Default: reimplement algorithms, copy nothing. Acceptance: decision
recorded; copy log stays empty or complete.

### WI-0.5 Verify README-only borrowed items
Read in Syne: `tools/history.py`, `cli/cmd_repair.py`, `cli/cmd_memory.py`,
`shell_guard.py`, `tools/fetch_url.py`, `tools/loop_detection.py`; in Mitra: `mcp_manager.py`,
`letta_tools/mcp_bridge_tool.py`. Update BORROWED_SOLUTIONS rows S9–S12 and M6 from
`[README]` to `[source]` with what was actually found. Acceptance: no `[README]` label left
for items scheduled in Phases 1–5, or the item is dropped.

---

## Phase 1 — Assistant foundation

### WI-1.1 Per-pillar provider settings (ADR 0003)
- `Config`: optional `assistant_llm_*`. **Group-wise inheritance**: if none of
  `ASSISTANT_LLM_PROVIDER/BASE_URL/MODEL/API_KEY` is set, the assistant uses the global group
  unchanged; if any is set, the group is explicit and provider and model are required (a
  config error otherwise) so an `anthropic` provider can never inherit an Ollama URL or model.
  The global fallback is **not** inherited; the assistant has a fallback only through
  `ASSISTANT_LLM_FALLBACK_*`. `ASSISTANT_LLM_MAX_TOKENS` is optional and inherits.
- Validation: there is currently none for `LLM_PROVIDER` (any value other than `openai`
  silently means Ollama), and the production value was not verified. Add validation
  `ollama|openai` for the global setting as a **warning first** (log and keep the current
  behavior) so a production start cannot break; `ollama|openai|anthropic` is strict for
  `ASSISTANT_LLM_PROVIDER`. `anthropic` is assistant-only: `EmbeddingService` and
  transcription have no Anthropic path. In an explicit assistant group: provider and model are
  required; the base URL is required for `ollama` and defaults to `https://api.openai.com` for
  `openai` and `https://api.anthropic.com` for `anthropic`; an API key is required for
  `openai` and `anthropic`.
- `factory.py`: `build_llm_provider(config, pillar="contacts"|"assistant")`; new
  `anthropic_provider.py` (Messages API, system prompt separated, same resilience knobs).
  Make the stop sequences a constructor parameter: unchanged default for contacts, none for the
  assistant.
- `app/main.py`: build a second `LLMService` for the assistant and inject it into
  `AssistantService` only; close both providers on shutdown (the bot does not call `aclose()`
  today).
- `.env.example` documents the new variables (placeholders only).
Acceptance: assistant on provider B while contacts stay on provider A (test asserts the
contact service never calls B); group-wise inheritance and the config-error case; no fallback
inheritance; assistant calls carry no contact stop sequences; secrets never logged.
Tests: `test_llm_providers.py` (+ new cases), config tests.

### WI-1.2 Assistant context compiler
`assistant_context.py` compiles typed blocks: persona, directives (empty until WI-3.7),
memory facts (empty until WI-1.3), recent window, current local time/timezone, open tasks
(from WI-3.1 when present). Version the policy in `prompt_registry` (new assistant policy
version) so traces record it. `AssistantService.reply` uses it instead of inline system prompt.
Acceptance: existing assistant tests pass; snapshot tests for block ordering and budget.

### WI-1.3 Assistant memory (facts)
Per ADR 0005 (from WI-0.1b). Behavior:
- Explicit "remember …" in assistant chat → `permanent`, source `user_confirmed`.
- Auto-capture (setting `assistant_memory_capture_enabled`, default **on** by the owner's decision of
  2026-09-27; the assistant decides what to remember): write filter in three layers —
  rules (skip greetings/one-word/question-only), local LLM evaluator
  (`assistant_memory_filter`, JSON out, strict parse, any doubt = skip), similarity dedup against
  existing memories. Only the owner's own assistant-chat messages are candidates.
- Safeguards, part of this work item because capture is on: a short "🧠 Запомнил: …" note with a
  [Забыть] button after each stored memory (setting `assistant_memory_notify`, default on);
  `/memory` (list) and `/memory forget <id>`; a `memory_filter` suite in the assistant eval set
  (`app/evals/assistant_eval.py`, WI-1.6 runner) with store/skip cases in ru and en that must pass 100%
  on the critical `never-store` category (secrets, one-off chatter, tasks, other people's private data)
  before the filter is enabled.
- Memory is shared by all assistant profiles of the owner (`profile_id` null).
- **Append-only writes** (verified in Syne's source; see BORROWED_SOLUTIONS S3–S5): a
  write never overwrites. Similarity `>=0.85` within the same category → skip as duplicate;
  anything else → insert. In-place edits only via `/assistant memory edit` with confirmation.
- **Conflicts are resolved at recall time**: same category, both similarity to the query
  `>0.5`, different content → higher source priority wins
  (`user_confirmed 3 > observed 2 > auto_captured/system 1`, unknown 0), tie → newer;
  results carry `authoritative` / `conflicted` (+ `conflicts_with`) and the context
  compiler marks conflicted facts as possibly outdated.
- Ranking: `score = similarity + log2(recall_count + 1) * weight` (default weight 0.02).
- Transient memories carry `recall_count` and `updated_at`; capped pool
  (`assistant_memory_max_transient`, default 500); eviction lowest
  `effective_recall = recall_count − hours_since_touch × α` first, then oldest (lazy decay,
  no per-event writes to other rows); permanent never evicted; auto-promotion threshold
  dormant by default.
- Filter prompt DO-NOT-STORE list includes tasks/reminders (they belong in Tasks), bug
  reports, self-critique and frustration (BORROWED S2).
- Retrieval: top-k semantic search injected into context (WI-1.2) for messages of ≥2 words.
- Commands: `/assistant memory list|forget <id>|search <q>`.
Acceptance: unit tests for each threshold band, priority tie-breaks, eviction, isolation
(profile A never sees profile B), and that filtering failure never blocks a reply.
Migration: `assistant_memories` (+ embeddings table). Tests include upgrade path.

### WI-1.4 Assistant history search
Semantic search over the profile's message archive with `search` (previews) and `expand`
(context around anchor ids); used by the assistant when the recent window is not enough.
Reuses the existing embedding index pattern (`conversation_message_embeddings`) keyed by
the assistant's negative memory key. Acceptance: finds a paraphrased old message beyond the
window in a synthetic test; respects profile isolation.

### WI-1.5 Contact fact dedup/conflict (contact pillar, Eval-gated)
Apply the WI-1.3 similarity and source-priority rules to `contact_facts_service` only if
WI-0.1b shows the gap. Must preserve owner-approval invariants. Acceptance: Eval Lab gate
passes; no regression in `test_contact_facts_service.py`.

---

## Phase 2 — Operations and observability (parallel to P1)

### WI-2.1 `/status` and `/repair`
Owner-only commands. `/status`: DB reachable, per-pillar provider ping, embedding model
+ index state, `BackgroundWorker.health()`, heartbeat last tick. `/repair`: safe
idempotent fixes only (release expired leases, re-register jobs message); never edits
user data. Acceptance: fake-service tests; non-owner rejected.

### WI-2.2 Resumable re-embed job
Durable job `reembed_index` (registered in `app/api/main.py`) that re-embeds recall and
assistant memory vectors after the embedding model changes; progress in `recall_index_meta`
or equivalent; resumable via idempotency key per batch. Command/endpoint triggers it.
Acceptance: interrupted run resumes; dimension change handled; test with fake embedder.

---

## Phase 3 — Tasks, follow-up and the heartbeat (core of M1)

### WI-3.1 Task storage and service
Table `assistant_tasks` exactly as in ARCHITECTURE §4 (`owner_id` BIGINT; UTC text timestamps
in the fixed format; `utc_iso()` helper), repository, `TaskService` in
`app/services/assistant_task_service.py`: `create/list/get/update/complete/snooze/drop`, the
transitions of ARCHITECTURE §5.2 that belong to the service (create → `next_check_at`,
snooze, done, drop, recurring roll-forward), recurrence next-occurrence calculation, owner
timezone conversion via `ProfileService.effective_timezone(owner_id)` validated with
`ZoneInfo` (invalid → configured default, logged once). Decisions: untimed tasks are allowed
(`due_at` NULL, never pushed); a date-only task gets `assistant_default_time`; a recurring task
is updated in place (no new row); `max_attempts` NULL means the setting (≥ 1). Tasks are
**owner-level** (no active assistant profile needed) and **per owner** (`admin_user_ids` may
hold several admins). This WI does **not** write `assistant_task_runs` (WI-3.12).
Decisions that closed review gaps: `TaskService.create(owner_id, title, due_utc: datetime | None,
date_only: bool, recurrence, source)` takes a **UTC-aware** datetime (the caller converts local
time with the owner's zone); titles over 200 characters are rejected with a message, not
truncated; recurrence grammar in M1 is `daily`, `weekdays` or `weekly:<one weekday>`; a recurring
task never gets `completed_at`; `update`/edit follows the "edit `due_at`" row of ARCHITECTURE §5.2
(reopening is unsupported); `id` is `Integer` autoincrement and `owner_id` `BigInteger`; the
repository offers `insert`, `get`, `list_for_owner(filter)` and `update_where(id, expected: dict,
values)` returning the row count (all conditional updates go through it); `lease_token` column.
This WI also delivers `app/services/assistant_settings.py` with `AssistantSettings` (typed,
defensive per-owner accessor over `bot_settings`: `<key>:<owner_id>`, defaults, invalid value →
default plus one log line) and the injectable `Clock` (`now() -> aware UTC datetime`,
constructor-injected into services), because WI-3.4, 3.11 and 3.14 all need them.
Creates the migration and the upgrade-test helper (ARCHITECTURE §9).
Acceptance: lifecycle and recurrence tests on an injected clock, including DST with an
injected DST zone; migration upgrade test from head `99aabbccdde0`; owner isolation; string
comparison of stored timestamps orders correctly.

### WI-3.2 Commands and buttons
`app/handlers/tasks.py`: `/task add <when> <title>`, `/tasks` (today/overdue/all),
`/task done|drop|snooze <id>`; inline buttons `task:done|snooze|drop`. Owner-only.
Time parsing per **ADR 0004** in `app/services/assistant_time_grammar.py` (pure functions):
own grammar for the frequent ru/en forms, `dateparser~=1.4` (added to `requirements.txt` in
this WI, imported lazily) only as a guarded fallback for the residue. The test set is
[DATE_CASES.md](DATE_CASES.md): rules R1–R10, 31 single phrases and 9 sentences, including
the silent-failure cases. The grammar extracts the time expression from anywhere in the text
and removes it; the remainder is the title (R8). The confirmation draft, its in-memory store
and callback data follow ARCHITECTURE §5.1 (including the pending-input state for every "ask"
outcome and for "Изменить"); callback handlers check task ownership (ARCHITECTURE §5.3). The
commands `/task done|drop|snooze|edit <id> …` also require `task.owner_id == caller` (an admin
must not touch another admin's task); `/task edit <id> <when>` is the M1 edit path. An update
that matches 0 rows answers "already changed". Title rules (DATE_CASES R8, R11): strip the
leading trigger word and connectors (`мне`, `to`), keep the rest. Commands work with no active
assistant profile. `/pause` and `/resume` belong to WI-3.11.
Register handlers in `app/main.py`; route callbacks in `callbacks.py`.
Acceptance: every row of DATE_CASES.md passes with an injected clock and zone; callback tests
including a callback from a different admin on someone else's task; non-owner rejected;
private chat only (ignore business updates like `assistant_command` does); a test shows
`dateparser` is reached only from the fallback path.

### WI-3.3 Trigger-phrase capture (M1)
Routing decision: in the owner's private direct chat, a text message whose start matches a
trigger phrase (`напомни`, `напомнить`, `remind me`, `задача:`, `task:`) goes to task capture
**before** the assistant and contact routing in `messages.py`, with or without an active
profile, gated by `assistant_task_triggers_enabled` and **not** by `ai_replies_enabled`.
Anything else keeps today's routing. No LLM is involved; the confirmation draft is the one from
ARCHITECTURE §5.1. Acceptance: trigger text never reaches the contact pipeline or Suggest
Inbox; non-trigger text routes exactly as before (regression tests for `messages.py`); never
writes without confirmation; the setting turns it off.

### WI-3.3b LLM extraction of tasks (M2)
For free-form phrases without a trigger inside an active assistant chat: `assistant_task_parse`
(JSON), then the same confirmation. Acceptance: malformed JSON falls back to a clarifying
question; covered with a fake LLM; part of the WI-1.6 eval set.

### WI-3.4 Action model, executor and log
`app/services/assistant_actions.py`: frozen `Action` dataclasses and `ActionExecutor`
implementing the state machine of ARCHITECTURE §5.2 (its table **is** the acceptance
specification): pause and blocked checks, quiet-hours and cap deferral with one aggregated,
deduplicated log row (leased rows skipped), lease **with a token**, send with a 10 s
`asyncio.wait_for` timeout, token-conditional confirmation with retry on a locked database,
failure classification (`RetryAfter`, network, `Forbidden` → blocked flag, `BadRequest`), the
storm digest as `NotifyOwner(kind="digest")` counted once against the cap, snooze buttons of
15 min, 1 h and 3 h, i18n keys under `assistant.task.*`, `run_id` = uuid4 hex per tick,
suppression reasons `paused`, `blocked`, `quiet_hours`, `cap`, `lease_lost`, logging to
`assistant_action_log`. Uses `AssistantSettings` and `Clock` from WI-3.1.
Risk classes and the autonomy policy are **not** part of M1 (Phase 4). Table + repository +
migration.
Acceptance: one test per row of the §5.2 table; concurrent lease test (two executors, one
notification); a failed send leaves `attempts` unchanged and is retried with the stated
backoff and its lease cleared; a snooze or a recurring Done pressed during an in-flight send is
**not** overwritten by the send-ok update (token mismatch → 0 rows); a simulated crash between
send and confirmation yields at most one duplicate per crash and never a lost reminder;
deferral writes one log row per owner and window, not one per task per tick; a locked database
during the lease skips the task, and during confirmation is retried and never counted as a
failed send; the storm digest is not repeated on the next tick; a recurring task that gave up
is rolled forward at its next occurrence.

### WI-3.5 Heartbeat tick
`app/services/assistant_heartbeat_service.py` with the `Decider` protocol and `RuleDecider`
(ARCHITECTURE §5.2), looping over `admin_user_ids` ∩ owners that have a selectable task
(snoozed-only owners included via `next_check_at`). `app/jobs/assistant_jobs.py` registers the
60 s `JobQueue` job exactly as ARCHITECTURE §2 rule 5 (guard for `job_queue is None` like
greetings). Sends via `context.bot`; writes `assistant_heartbeat_last_tick` and counters; NoOp
ticks are not logged. Notification text is templated (no LLM in M1; optional LLM wording is an
M2 item). The end-of-day digest is WI-3.14; ignore/pause logic is WI-3.11.
Acceptance: table-driven `RuleDecider` tests (due, follow-up, last reminder, roll-forward of a
recurring task that gave up, `gave_up_at` is set once, a non-recurring gave-up task is not
selected again, a recurring gave-up task is selected at its next occurrence);
downtime-storm digest; the tick survives an exception in one task and in one owner (others
still processed); no LLM call in the default configuration; a restart test: overdue tasks are
picked up by the first tick.

### WI-3.6 Mini App: Tasks and Activity
Admin API endpoints (initData-auth, owner only; every task endpoint scoped to the caller's own
`owner_id`; assistant settings limited to a whitelist of keys scoped to the caller, because the
existing `PUT /admin/settings/{key}` accepts any key from any admin): list/create/update/
complete/snooze/drop tasks; list action log (paging, filters); read/write assistant settings (quiet hours,
follow-up interval/attempts, caps, pause state).
Mini App tabs "Tasks" and "Activity" with inline JS and existing i18n mechanism.
Acceptance: API auth tests (`test_api_auth.py` pattern); `node --check`; manual UI check.

### WI-3.7 Directives
Table `assistant_directives`, service, `/assistant directive add|list|del`, Mini App editor.
Active directives compiled into context (WI-1.2); goals/standing instructions listed in
the heartbeat context for later deciders. Acceptance: limits enforced; isolation per profile.

### WI-3.16 Web search grounding for the assistant (owner-asked lookup)
Not a tool call and not part of the Phase 4 Consent Gate (WI-4.1/4.2/4.3): a direct lookup for a
question the owner asked this turn, the same shape as `weather_service.py` for contacts. Backend
options, current pricing/limits and the decision are in
[ADR 0006](../adr/0006-web-search-grounding.md), accepted 2026-09-27: a self-hosted SearXNG
instance the owner runs themselves; HelloMate is only an HTTP client to its `SEARXNG_BASE_URL`.
A `WebSearchService`
behind one interface (`search(query) -> list[SearchResult(title, url, snippet)]`) so the backend is
a config choice; a cheap keyword pre-filter (`needs_search`, the `is_weather_query` pattern) so
ordinary chat never triggers a network call; one new context block in `assistant_context.py` with
an explicit "cite the URL, never imply you searched when you did not" rule alongside
`CAPABILITY_RULES`; the reply must show the source URL(s).
Acceptance: the pre-filter's yes/no decisions are covered by the assistant eval gate (no network
needed); a synthetic-backend test proves the citation rule and the "never search silently" rule;
isolation per owner (no query or result crosses to another owner or a contact).

### WI-3.8 Commitment proposals and contact-derived signals (off by default)
The bridge between the pillars (ARCHITECTURE §7). A contact-side service extracts promises
from **owner-authored** messages only (`authored_by="owner"`) and creates a proposal for
the owner ("Create task: send the document to Anna, tomorrow?" with a button); the assistant
receives only approved tasks (`source="proposal"`, `origin_ref` to the proposal). Also a
read-only signal interface (aggregate facts: days since last reply, next birthday) with
the provider-locality guard. Optional draft preparation for a nudge goes to the Suggest
Inbox as a draft, never sent automatically.
Acceptance: contact-authored text never creates a task; proposals need owner approval and
show provenance; signals refuse when the provider is non-local without opt-in; no contact
message text crosses the signal interface; extraction is Eval-gated (contact pillar).

---

### Items added by the 2026-09-26 review (the phase is in the ID)

### WI-3.9 Voice input for the assistant
**Deferred by the owner on 2026-09-26; not in M1.** No transcription model will be used for now.
The text below is kept for a later decision.

Depends on WI-3.3 and WI-0.1a (E: transcription availability); **blocked until the configured
transcription path is verified** in the target environment. In `voice.py`, after
transcription and **before** `memory_service.record_user_message` and the Suggest Inbox draft,
an owner transcript that starts with a trigger phrase goes to task capture (the confirmation
shows the transcript). For an admin in the private direct chat with triggers enabled the
handler must transcribe **before** the existing `reply_mode == "off"` early return (today that
return drops owner voice when the global reply mode is `off`); add an `is_business_update`
guard like `assistant_command` has. The pending-input check of ARCHITECTURE §5.1 comes first.
Non-trigger voice keeps today's behavior (including `off`: the transcript is then discarded). Routing voice to an active
assistant profile is a separate later item. Also resolve the `reply_mode = "auto"` fallback
in `voice.py` so no path can send to a contact (report to the owner; fix under the contact
pillar's rules). Acceptance: trigger voice never lands in contact memory or the Suggest
Inbox; non-owner voice is unaffected; transcription failure gives a clear message and
creates nothing.

### WI-3.10 Export, full delete and retention
`/assistant export` (owner data as a file), `/assistant wipe` (tasks, memories, directives,
action log, assistant history) with confirmation; retention job that prunes the action log
and finished task runs after a configurable age. Acceptance: wipe leaves contact data intact.

### WI-3.11 Backoff, auto-pause and `/pause`
Owner-level ignored streak, interval multiplication, auto-pause, `/pause <N>m|<N>h|<N>d|until
HH:MM` (max 30 days), `/resume` (answers with a digest of due and overdue tasks), one message on
auto-pause; all exactly as ARCHITECTURE §5.2 ("Ignored notifications"). Any task button or
task command resets the streak and clears auto-pause; a past `until HH:MM` means tomorrow. The
`assistant_blocked` flag (bot blocked by the owner) is separate and is cleared by **any**
inbound owner update (register a cheap early handler for this).
Acceptance: table-driven tests including grammar errors of `/pause`; paused owners get no
pushes but `/tasks` still lists everything; the streak is per owner, not per task.

### WI-3.12 Task run history
`assistant_task_runs` for recurring tasks: per-occurrence outcome and notification count;
`/tasks stats` and Mini App view (streaks, missed rate). Not part of M1: this WI creates the
table and starts writing runs on done, roll-forward and miss; it depends on WI-3.1 and
WI-3.4 and back-fills nothing.

### WI-3.13 Unify existing features with the assistant
Scope from the WI-0.1b gap table: greeting rules and birthdays surfaced as tasks/proposals,
mood entries as a journal the assistant can reference, `/remember` notes as assistant
memory candidates (reuse before building `assistant_memories`), weather in daily digests.

### WI-3.14 End-of-day digest (M1)
Depends on WI-3.5 and WI-3.11 (pause and blocked state). Once per owner-local day at
`assistant_digest_time` (trigger `>=`, its own owner selector, "overdue" = gave-up or overdue by
more than one local day, date written after a confirmed send): up to 10 tasks with buttons
Done / Tomorrow / Drop, exactly as ARCHITECTURE §5.2. Not sent to paused owners; counts
as one notification against the daily cap; `assistant_last_digest_date` prevents repeats.
Acceptance: one digest per day across restarts; nothing sent when there is nothing overdue;
"Tomorrow" moves `next_check_at` to the next day's default time and resets attempts.

### WI-1.7 Structural isolation of assistant rows (from WI-0.1b)
Today assistant history is separated only by the negative key `-(10_000_000_000_000 + profile_id)`
in `conversation_messages`; no assistant row is embedded, extracted or summarized yet (BASELINE H3).
- **Step 1, no schema change.** `app/services/assistant_scope.py` with `is_assistant_key(user_id)`;
  filter to contacts (`user_id > 0`) in `recall_index_stats`, the examples statistics, the admin roster
  and stats, the history export and every recall query. Guard tests insert an assistant-keyed message,
  embedding and event and assert that no contact statistic, roster, export or recall query sees it.
- **Step 2, together with WI-1.4** (when assistant messages are first embedded). Add
  `scope` (`contact` | `assistant`, NOT NULL, default `contact`) to `conversation_messages` and
  `conversation_message_embeddings`, backfilled from the sign of `user_id`, with an index
  `(scope, user_id)`; repositories take the scope explicitly. In the same migration widen the `user_id`
  columns that can hold assistant keys to `BigInteger` (SQLite batch operations; needed for a future
  PostgreSQL move). Upgrade test per ARCHITECTURE section 9.
Acceptance: step 1 guard tests pass; step 2 upgrade test keeps old rows and assigns the right scope;
`recall_index_stats` counts contacts only.

### WI-1.6 Assistant eval sets
Synthetic ru/en cases for task parsing (start from DATE_CASES.md: dates, relative times,
ambiguities, DST, silent-failure classes) and for the
memory filter (store/skip); an offline runner beside Eval Lab reporting accuracy and
failures. Acceptance: runs in CI without network; a regression drops the score visibly.

### WI-2.3 Cloud budget guard
Per-pillar usage from `generation_runs` token counts and a configurable price table; monthly
cap `assistant_monthly_budget_usd`; on reaching it the assistant falls back to local or
declines politely; usage shown in `/status` and Mini App.

### WI-2.4 Local-model priority
When contact and assistant share a local model, contact draft generation has priority
(semaphore or priority queue in front of the assistant `LLMService`); measure added
latency in a test with a fake slow provider.

### WI-2.5 SQLite hardening
Production runs SQLite (single file, three writers: bot loop, API thread, `BackgroundWorker`).
In `db.py` set, for every SQLite connection (SQLAlchemy `connect` event): `journal_mode=WAL`,
an explicit `busy_timeout` (for example 30 s) and `synchronous=NORMAL`; use `BEGIN IMMEDIATE`
for the lease and other read-then-write statements; keep write transactions short. Check
that backups use the online `.backup` API (not a plain file copy of a WAL database) and
document the procedure without infrastructure details. Acceptance: a two-thread contention
test does not raise `database is locked`; fresh databases and tests use the same pragmas as
production; the executor retries once on `database is locked`.

### WI-2.6 Vectorized, off-loop similarity search
`cosine_similarity` in `embedding_service.py` unpacks and multiplies in pure Python and recall
loads every embedding of a contact: measured on 2026-09-26, about 0.12 s per 1,000 vectors of
1,024 dimensions (0.35 s for today's largest contact of ~3,000, about 2.4 s at 20,000), and it
blocks the bot's event loop. Replace it with a vectorized search over pre-normalized vectors
(for example `numpy`, or an in-memory normalized matrix cached per user and invalidated on
index writes), and run it with `asyncio.to_thread` or an executor. Keep the storage format
(float32 blobs) so no re-embedding is needed. Evaluate `sqlite-vec` only if a single owner's
corpus passes about 100,000 vectors. Acceptance: same top-k results as the current function on
a fixture; at least 10× faster on 5,000 vectors; the event loop is not blocked during search.

## Phase 4 — Tools with consent (design detail deferred)

- WI-4.1 Tool registry: name, schema, risk class, permission; owner-only.
- WI-4.2 Consent Gate: suspend call, inline Yes/No (owner-only), single-use approval,
  re-armed on tainted turns (attachment, URL, external fetch), logged.
- WI-4.3 First read-only tools: web search, URL fetch (SSRF-hardened: block private ranges,
  redirects re-checked), notes. Each call in the action log.
Phase 4 also introduces the autonomy-level setting (default 0) and the risk-class policy the
Consent Gate needs (ARCHITECTURE §6); Phase 5 (WI-5.2) is the first user of levels 1–2.
Write a detailed spec after M1 is used for a few weeks; requirements will be clearer.

## Phase 5 — Extensibility (deferred)
- WI-5.1 MCP client bridge. - WI-5.2 Autonomy levels 1–2. Details below.

MCP client bridge (per-server allowlist, every call through the Consent Gate), document
input for the assistant, streaming replies (Telegram Bot API 10.1 supports streamed text;
PTB 22.8 fully supports 10.0, check the version first), autonomy levels 1–2 (LLM `Decider`
proposing actions, offline evaluation from the action log before enabling). Voice input was
moved to WI-3.9.

---

## Rollout and safety notes

- Ship behind settings that default to conservative values; tasks and heartbeat do nothing
  until a task exists.
- Deploy is a separate authorized operation (`docs/ITERATION_PIPELINE.md`); migrations run
  automatically on container start, so test the upgrade path first.
- Changing an embedding model requires re-embedding (WI-2.2).
- Keep real infrastructure details, owner ids and tokens out of the repository.

## Open decisions (defaults chosen, adjust in review)
1. Follow-up: 30 min interval, 3 attempts, quiet hours 22:00–08:00, cap 20/day.
2. Missed tasks do not carry over automatically; the end-of-day digest asks the owner.
3. Contact-derived signals and commitment proposals stay off until the owner enables them.
4. Backoff: factor 2, auto-pause after 3 ignored notifications in a row.
5. Cloud budget defaults to zero (local only) until the owner sets a cap.
6. Default task time 09:00, digest at 20:00, task triggers `напомни`, `напомнить`, `remind me`,
   `задача:`, `task:` (all configurable).
7. Production uses SQLite (verified 2026-09-26). Open: set WAL and an explicit busy timeout in
   `db.py` for all connections (WI-0.1a D decides); keep SQL portable to PostgreSQL.
8. PTB is pinned `~=22.7` (Bot API 10.0 is fully supported in 22.8); no upgrade is needed for M1.
