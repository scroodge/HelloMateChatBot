# Personal assistant: implementation spec

Status: proposal, 2026-09-26. Read [ARCHITECTURE.md](ARCHITECTURE.md) and ADRs
`0001`–`0003` first. Each work item (WI) is sized for one PR and can become one GitHub
issue (`docs/agents/issue-tracker.md`, label `ready-for-agent` once accepted).

Common definition of done for every WI:

- Behavior lives in services; handlers/routes stay thin.
- User-facing strings added to **both** `app/i18n/locales/ru.json` and `en.json`.
- Schema change → Alembic revision chained to the current head (`99aabbccdde0` at the
  time of writing; re-check with `.venv/bin/python -m alembic heads`) + upgrade test
  from the previous schema with representative rows; SQLite batch ops; portable SQL.
- Tests: `.venv/bin/python -m pytest` (focused tests first); `.venv/bin/python -m ruff check .`
  and `.venv/bin/python -m black --check .` on changed files.
- Mini App edits: `node --check` on the extracted inline script; check the UI flow.
- Synthetic fixtures only; placeholder ids like `100000001`; no secrets or real infra in the repo.
- Contact-facing changes: Eval Lab gate (`docs/EVAL_LAB_AGENT_RUNBOOK.md`).

Progress is tracked in [BACKLOG.md](BACKLOG.md); borrowed designs and their evidence are
in [BORROWED_SOLUTIONS.md](BORROWED_SOLUTIONS.md). Before starting a WI read the backlog
and agentmemory; after any state change update both (rules in the backlog).

Dependency order: P0 → P1 (WI-1.1 first) → P3 (WI-3.1 first). P2 and P1 are parallel.
The first shippable milestone is **M1 = P0 + WI-1.1 + P3 (WI-3.1–3.5)**: local model,
reminders with follow-up.

---

## Phase 0 — Baseline and docs

### WI-0.1 Gap table
Read `memory_service`, `contact_facts_service`, `summary_service`, `recall_service`,
`rag_service`, `assistant_service`, `background_worker`, `settings_service`.
Write `docs/assistant/BASELINE.md`: for each borrowed idea (write-time memory filter,
similarity conflict resolution, permanent/transient facts, history search, re-embed
command, diagnostics) mark **exists / partial / missing** with file references.
Decide whether assistant memory reuses `documents`/`rag_service` or gets
`assistant_memories`. Acceptance: table complete, decision recorded as ADR 0004.

### WI-0.2 Provider compatibility check
Verify how `OpenAIProvider` builds request URLs from `LLM_BASE_URL` and confirm what
value works for OpenRouter (and whether extra headers are needed). Record in BASELINE.md;
add a provider test with a mocked HTTP transport. Acceptance: documented base URL and test.

### WI-0.3 Baseline runs
Run the full test suite and the Eval Lab fixture run; record pre-existing failures.
Acceptance: results in BASELINE.md, no code change.

---

## Phase 1 — Assistant foundation

### WI-1.1 Per-pillar provider settings (ADR 0003)
- `Config`: optional `assistant_llm_*` (+ fallback); validation like the global ones; empty
  inherits. `LLM_PROVIDER` allowed values extended with `anthropic`.
- `factory.py`: `build_llm_provider(config, pillar="contacts"|"assistant")`; new
  `anthropic_provider.py` (Messages API, system prompt separated, same resilience knobs).
- `app/main.py`: build a second `LLMService` for the assistant and inject it into
  `AssistantService` only.
- `.env.example` documents the new variables (placeholders only).
Acceptance: assistant on provider B while contacts stay on provider A (test asserts the
contact service never calls B); empty settings inherit; secrets never logged.
Tests: `test_llm_providers.py` (+ new cases), config tests.

### WI-1.2 Assistant context compiler
`assistant_context.py` compiles typed blocks: persona, directives (empty until WI-3.7),
memory facts (empty until WI-1.3), recent window, current local time/timezone, open tasks
(from WI-3.1 when present). Version the policy in `prompt_registry` (new assistant policy
version) so traces record it. `AssistantService.reply` uses it instead of inline system prompt.
Acceptance: existing assistant tests pass; snapshot tests for block ordering and budget.

### WI-1.3 Assistant memory (facts)
Per ADR 0004 (from WI-0.1). Behavior:
- Explicit "remember …" in assistant chat → `permanent`, source `user_confirmed`.
- Auto-capture (setting, default **off** at first): write filter in three layers —
  rules (skip greetings/one-word/question-only), local LLM evaluator
  (`assistant_memory_filter`, JSON out), similarity dedup against existing memories.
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
WI-0.1 shows the gap. Must preserve owner-approval invariants. Acceptance: Eval Lab gate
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
Table `assistant_tasks` (ARCHITECTURE §4), repository, `TaskService`:
`create/list/get/update/complete/snooze/drop`, recurrence next-occurrence calculation,
owner timezone conversion (from `user_profiles.timezone`, UTC in storage).
Acceptance: lifecycle and recurrence tests on a fixed clock, incl. DST boundaries;
migration upgrade test; owner isolation.

### WI-3.2 Commands and buttons
`app/handlers/tasks.py`: `/task add <when> <title>`, `/tasks` (today/overdue/all),
`/task done|drop|snooze <id>`; inline buttons `task:done|snooze|drop`. Owner-only.
Deterministic time parser in `assistant_task_service` (ru/en) with ambiguity → ask.
Register handlers in `app/main.py`; route callbacks in `callbacks.py`.
Acceptance: parser table tests (`18:00`, `завтра 9:30`, `через 2 часа`, `в пятницу`),
callback tests, non-owner rejected, private chat only (ignore business updates like
`assistant_command` does).

### WI-3.3 Natural-language capture with confirmation
In assistant chat, detect task intent; try deterministic parse, then LLM extraction
(`assistant_task_parse`, JSON). Always show a confirmation with buttons before writing.
Acceptance: never writes without confirmation; malformed LLM JSON falls back to a
clarifying question; covered with a fake LLM.

### WI-3.4 Action model, executor and log
`assistant_actions.py`: frozen `Action` dataclasses, risk classes, `ActionExecutor`
(autonomy policy, quiet hours, daily cap, attempt cap, conditional claim update, logging to
`assistant_action_log`). Table + repository + migration.
Acceptance: policy matrix tests, cap/quiet-hours suppression logged with reasons,
concurrent claim test (two executors, one notification).

### WI-3.5 Heartbeat tick
`assistant_heartbeat_service.py` with `Decider` protocol and `RuleDecider` (ARCHITECTURE
§5.2). `app/jobs/assistant_jobs.py` registers a 60 s `JobQueue` job (guard for
`job_queue is None` like greetings; `max_instances=1`, `coalesce=True`). Sends via
`context.bot`; writes `assistant_heartbeat_last_tick`. Optional LLM wording is behind
a setting and falls back to templated text on any error.
Acceptance: table-driven `RuleDecider` tests; downtime-storm digest; tick survives an
exception in one task (others still processed); no LLM call in default configuration.

### WI-3.6 Mini App: Tasks and Activity
Admin API endpoints (initData-auth, owner only): list/create/update/complete/snooze/drop
tasks; list action log (paging, filters); read/write assistant settings (quiet hours,
follow-up interval/attempts, caps, autonomy level shown read-only at 0).
Mini App tabs "Tasks" and "Activity" with inline JS and existing i18n mechanism.
Acceptance: API auth tests (`test_api_auth.py` pattern); `node --check`; manual UI check.

### WI-3.7 Directives
Table `assistant_directives`, service, `/assistant directive add|list|del`, Mini App editor.
Active directives compiled into context (WI-1.2); goals/standing instructions listed in
the heartbeat context for later deciders. Acceptance: limits enforced; isolation per profile.

### WI-3.8 Contact-derived signals (optional, off by default)
Read-only signal interface (aggregate facts only) and provider-locality guard from
ARCHITECTURE §7. Acceptance: refuses when provider non-local and opt-in absent; test that
no contact message text can cross the interface.

---

## Phase 4 — Tools with consent (design detail deferred)

- WI-4.1 Tool registry: name, schema, risk class, permission; owner-only.
- WI-4.2 Consent Gate: suspend call, inline Yes/No (owner-only), single-use approval,
  re-armed on tainted turns (attachment, URL, external fetch), logged.
- WI-4.3 First read-only tools: web search, URL fetch (SSRF-hardened: block private ranges,
  redirects re-checked), notes. Each call in the action log.
Write a detailed spec after M1 is used for a few weeks; requirements will be clearer.

## Phase 5 — Extensibility (deferred)
MCP client bridge (per-server allowlist, every call through the Consent Gate), voice and
document input for the assistant, autonomy levels 1–2 (LLM `Decider` proposing actions,
offline evaluation from the action log before enabling).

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
3. Contact-derived signals stay off until the owner enables them.
