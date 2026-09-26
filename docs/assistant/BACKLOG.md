# Personal assistant backlog

Single place to control plan execution. Scope and acceptance criteria live in
[IMPLEMENTATION_SPEC.md](IMPLEMENTATION_SPEC.md); borrowed designs in
[BORROWED_SOLUTIONS.md](BORROWED_SOLUTIONS.md).

## Working rules (mandatory for agents)

1. **Read first.** At the start of a task read this file and query agentmemory
   (`memory_recall` / `memory_smart_search` and `memory_lesson_recall`, project `hellomate`).
2. **Update on every state change.** Move the item's `Status`, set `Updated`, add a short
   note (PR/commit, test result, blocker). One item `in-progress` per agent at a time.
3. **Write to agentmemory** whenever something is decided, finished or discovered, and when
   a backlog item changes state (`memory_save`, project `hellomate`; reusable lessons via
   `memory_lesson_save`). Do not store secrets, real infrastructure details or owner ids in
   this repository; those stay in private memory. The agentmemory MCP server is configured
   in the developer's Claude Code environment, not in this repository; if its tools are
   unavailable, note that in the item's Notes and tell the owner.
4. An item is `done` only when its acceptance criteria and the common definition of done
   in the spec are met and verified (tests run, results reported).
5. Adding or splitting items is allowed; keep IDs stable. Mirror to a GitHub issue when the
   item is accepted (`Issue` column).

Statuses: `todo` · `in-progress` · `blocked` · `done` · `dropped`.

## Milestones

- **M0 — Documentation and baseline:** P0 items.
- **M1 — Local assistant with task follow-up (trimmed after two reviews):** WI-0.1a, WI-0.2,
  WI-2.5, WI-3.1 … WI-3.5, WI-3.11 and WI-3.14. Voice (WI-3.9) is out of M1: the owner uses
  Telegram's own voice-to-text and no transcription model is planned. M1 makes no LLM call (WI-1.1 moved to M2); no memory, no LLM task extraction, no
  autonomy levels, no risk classes.
- **M2 — Memory and observability:** WI-1.2 … WI-1.4, WI-2.x, WI-3.6, WI-3.7.
- **M3 — Tools and extensions:** Phases 4–5.

## Items

| ID | Title | Phase | Status | Depends | Issue | Updated | Notes |
|---|---|---|---|---|---|---|---|
| DOC-1 | ADRs 0001–0003, ARCHITECTURE, IMPLEMENTATION_SPEC, overview (now `README.md`) | P0 | done | — | — | 2026-09-26 | Uncommitted at time of writing |
| DOC-2 | BORROWED_SOLUTIONS, BACKLOG, agent rules in AGENTS.md | P0 | done | DOC-1 | — | 2026-09-26 | Syne is Apache-2.0; Mitra has no license |
| DOC-3 | Apply plan-review fixes to docs (timezone, multi-owner, owner-level tasks, delivery, M1 scope) | P0 | done | DOC-2 | — | 2026-09-26 | Review findings in agentmemory |
| DOC-4 | Docs cleanup, ADR 0004 (date parsing), docs/assistant/README.md | P0 | done | DOC-3 | — | 2026-09-26 | Removed PHASE_6_7_PLAN, PROJECT_ANALYSIS, PERSONAL_ASSISTANT_PLAN, memory/project_business_reply_mode (all in git history) |
| DOC-5 | Apply independent readiness review: state machine, DATE_CASES, routing, UTC format, BigInteger, provider inheritance | P0 | done | DOC-4 | — | 2026-09-26 | Reviewer verdict was NOT READY; fixes applied |
| DOC-6 | Apply second readiness review (READY WITH FIXES): lease token, recurring give-up, storm digest, blocked flag, pending input, settings accessor, migration recipe, voice `off` ordering, WI-1.1 moved to M2 | P0 | done | DOC-5 | — | 2026-09-26 | A short third check is advisable once WI-0.1a is done |
| WI-0.1a | Baseline facts for M1 (isolation audit, time, routing, DB backend question, voice transcription) | P0 | done | — | — | 2026-09-26 | BASELINE.md A–E written with file:line refs. Findings: mixed naive/aware timestamps; `timezone_override` never written; voice handler has no owner branch; SQLite has no WAL/busy timeout (WI-2.5); OpenRouter has no transcription endpoint, Ollama `/api/transcribe` unverified. Three open questions for the owner listed in BASELINE.md |
| WI-0.1b | Full gap table + ADR 0005 (memory storage choice) | P0 | done | WI-0.1a | — | 2026-09-27 | BASELINE.md section H (what exists and whether the assistant uses it; borrowed ideas exists/partial/missing with file refs; findings; isolation proposal; 3 owner questions) + ADR 0005 (proposed: dedicated `assistant_memories` table, not `documents`). Key findings: vectors carry no model id, so a model change silently breaks recall (WI-2.2); no assistant row is embedded yet; `/remember` never reaches the assistant chat
| WI-0.2 | OpenRouter/OpenAI-compatible URL check | P0 | done | — | — | 2026-09-26 | Base URL `https://openrouter.ai/api`; test `test_openai_provider_openrouter_base_url`; no live call (needs owner authorization); BASELINE.md §G |
| WI-0.3 | Baseline test + Eval Lab run | P0 | done | — | — | 2026-09-26 | 310 tests pass; Eval Lab fixture 50/50; ruff/black show pre-existing findings (likely version drift), see BASELINE.md §F |
| WI-0.4 | Attribution decision (NOTICE file, repo license check) | P0 | done | — | — | 2026-09-26 | Decision: copy nothing, reimplement algorithms; no NOTICE file; recorded in BORROWED_SOLUTIONS §5 |
| WI-0.5 | Verify README-only borrowed items (S9–S12, M6) in source | P0 | done | — | — | 2026-09-26 | S9–S12 and M6 verified against source (Syne @993ed27, Mitra @eb870e3), no [README] left; `cmd_repair` is an install diagnostic, `syne/security.py` SSRF check not read |
| WI-1.1 | Per-pillar provider settings (+ anthropic provider) | P1 | done | WI-0.2 | — | 2026-09-26 | `Config.assistant_llm_*` (group-wise inheritance in `resolve_assistant_llm`; explicit group needs provider and model, base URL for ollama, key for openai/anthropic; global fallback never inherited; max tokens inherit), warning for an unknown `LLM_PROVIDER` (behaviour unchanged), new `AnthropicProvider` (Messages API), stop sequences as a constructor parameter (contacts unchanged, assistant none), `build_llm_provider(config, pillar)`, separate `LLMService` for `AssistantService`, all providers closed on shutdown, API keys hidden from `repr`. `.env.example` documents the variables. Behaviour change to know: the existing assistant-profile mode no longer sends the contact stop sequences (they could cut assistant answers). Nothing changes in production until `ASSISTANT_LLM_*` is set. 52 LLM tests. Found, unrelated: `tests/test_weather_service.py` fails after about 20:00 Minsk time because the service reads the real clock
| WI-1.2 | Assistant context compiler | P1 | todo | — | — | 2026-09-26 | |
| WI-1.3 | Assistant memory (append-only, recall-time conflicts, decay v3) | P1 | todo | WI-0.1b | — | 2026-09-26 | Owner decisions 2026-09-27: shared across profiles; auto-capture ON from the start (assistant decides); `/remember` = explicit permanent path. Ships with safeguards (visible 'Запомнил' note + forget button, `/memory`, memory eval suite must pass first). Storage per ADR 0005 (accepted)
| WI-1.4 | Assistant history search/expand | P1 | todo | WI-0.5 | — | 2026-09-26 | |
| WI-1.5 | Contact fact dedup/conflict (Eval-gated) | P1 | todo | WI-0.1b, WI-0.3 | — | 2026-09-26 | Only if gap confirmed |
| WI-2.1 | `/status` and `/repair` | P2 | done | WI-1.1 | — | 2026-09-26 | `/status` (read-only): database (backend, WAL), schema vs alembic head, provider ping per pillar (cheap GET, never a generation, never trips the circuit breaker; the assistant line says 'same as contacts' when the group is inherited), embedding model + index size, durable job queue stats, JobQueue jobs present, heartbeat last tick (stale after 180 s; info during the first 2 minutes), your reminder state (paused, auto-paused, blocked, counts), uptime. `/repair` (safe, idempotent): releases expired task leases of this owner, drops expired drafts/questions, re-registers a missing heartbeat job; only REPORTS a schema that is behind; never edits tasks, messages or settings. Owner-only, private chat, business updates ignored. Errors are shown as class names or 'HTTP <code>' only, no URLs or keys. `AssistantDiagnostics` returns keyed data, handlers translate (ru/en). 879 tests. `http_client.py` was reformatted by black on the way (it was the one file black flagged)
| WI-2.2 | Resumable re-embed job | P2 | todo | WI-0.5 | — | 2026-09-26 | |
| WI-3.1 | Task storage and service | P3 | done | — | — | 2026-09-26 | Table `assistant_tasks` + migration `aabbccddeef1` (head), `AssistantTasksRepository` (`update_where`), `AssistantTaskService`, `AssistantSettings`, `SystemClock`, `utc_iso`. 347 tests pass on Python 3.12 (33 new incl. DST, isolation, migration upgrade). Not wired into `main.py` yet (WI-3.2/3.4). Local `.venv` is Python 3.10: new code uses `datetime.UTC` (3.11+, the project target is 3.12), so run tests on 3.12 |
| WI-3.2 | `/task` commands, buttons, time parser | P3 | done | WI-3.1 | — | 2026-09-26 | Grammar `assistant_time_grammar` (all DATE_CASES rows + extras), guarded `dateparser~=1.4` fallback (lazy import), `AssistantTaskCapture` (drafts 10 min, pending 5 min), handlers `/task add|done|drop|snooze|edit`, `/tasks [today|overdue|all]`, `/cancel`, buttons `task:*`, pending-answer hook in `messages.py`, ru/en strings. 489 tests pass (Python 3.12). Not in this WI: recurrence phrases in the grammar (service supports it), sending reminders (WI-3.4), trigger phrases (WI-3.3), `/pause` (WI-3.11), voice. `dateparser` adds ~1.4 s to the first fallback call only |
| WI-3.3 | Trigger-phrase capture (text) with confirmation | P3 | done | WI-3.2, WI-0.1a | — | 2026-09-26 | `handle_trigger_text` in `handlers/tasks.py`, called from `messages.py` after the pending-answer hook and before assistant/contact routing; triggers `напомни(ть)`, `remind me`, `задача:`, `task:` (word-bounded); gated by `assistant_task_triggers_enabled` per owner, not by `ai_replies_enabled`; source `chat`. 524 tests pass. Text voice not covered (voice deferred)
| WI-3.3b | LLM extraction of tasks (free-form, active chat) | P3 | done | WI-3.3, WI-1.1, WI-1.6 | — | 2026-09-26 | `AssistantTaskExtractor` (`assistant_task_extractor.py`) + `handle_free_form_task`: in an ACTIVE assistant chat, a message without a trigger goes to the model only if the grammar reads a time in it or it has an intent cue (so ordinary chat costs no call). Purpose `assistant_task_parse`; the model returns JSON {is_task, title, when} and never computes dates: `when` must occur verbatim in the message (else dropped and the bot asks), the grammar resolves the time, the owner always confirms. Malformed output: a hint if a time was clearly present, and the normal assistant reply still follows; model errors never break the chat. Setting `assistant_task_extraction_enabled` (default on, toggle in the Mini App). Uses the assistant LLM group (WI-1.1). 837 tests pass. Eval-set coverage stays with WI-1.6
| WI-3.15 | Recurrence phrases in the task grammar ("каждый день в 9", "по будням", "каждую пятницу") | P3 | done | WI-3.2 | — | 2026-09-26 | Grammar returns the first occurrence and a rule; draft and created message show the repeat; edit keeps/replaces/drops the series (cases in DATE_CASES.md). Not supported: "каждые N часов", "каждый второй …", monthly |
| WI-3.14 | End-of-day digest | P3 | done | WI-3.5, WI-3.11 | — | 2026-09-26 | Evening digest in `AssistantHeartbeatService._evening_digest` + `ActionExecutor.send_evening_digest`: once per owner-local day from `assistant_digest_time`, overdue = gave up or due > 1 day ago, up to 10 tasks with Done / Tomorrow / Drop buttons, not sent to paused, blocked or disabled owners or inside quiet hours, one notification against the cap, `assistant_last_digest_date` written after a confirmed send; `TaskService.postpone_to_tomorrow` + `task:tomorrow:<id>` callback. 646 tests pass
| WI-3.4 | Action model, executor, action log | P3 | done | WI-3.1 | — | 2026-09-26 | `assistant_actions.py` (NotifyOwner/UpdateTask/NoOp, `ActionExecutor`: pause, blocked + 6 h probe, quiet hours, daily cap with one deduplicated log row, lease with token, 10 s send timeout, token-conditional confirm with lock retry, failure classes, storm digest), table `assistant_action_log` + migration `bbccddeeff02` (head), `AssistantActionLogRepository`, scheduling queries in the task repository. One test per §5.2 row. Decisions: first reminders are sent before follow-ups so the cap cannot starve a new task; `Defer`/suppress rows are logged, NoOp ticks are not; snooze buttons 15 min / 1 h / 3 h; strings under `assistant.task.*`
| WI-3.5 | Heartbeat tick (RuleDecider) | P3 | done | WI-3.4 | — | 2026-09-26 | `assistant_heartbeat_service.py` (`Decider` protocol, `RuleDecider`, `AssistantHeartbeatService.tick`: per-owner loop, an error in one owner or action does not stop the rest, `assistant_heartbeat_last_tick` + counters), `jobs/assistant_jobs.py` (60 s `JobQueue` job with explicit `max_instances/coalesce/misfire_grace_time`, `TelegramNotifier`), `note_owner_activity` clears the blocked flag on any owner update. No LLM call. 572 tests pass. Open for WI-3.11: `on_followup_sent` hook is ready but nothing raises `assistant_ignored_streak` or auto-pause yet, and there is no command to change quiet hours (default 22:00-08:00) until WI-3.11/3.6
| WI-3.6 | Mini App: Tasks and Activity | P3 | done | WI-3.4 | — | 2026-09-26 | API `app/api/assistant_routes.py` under `/admin/assistant/*` (tasks list/create/edit/complete/snooze/tomorrow/drop, settings GET/PUT, pause/resume, action log with paging), all scoped to the caller with a **strict** owner check (an empty `ADMIN_USER_IDS` admits nobody, unlike the older admin router); settings limited to a validated whitelist of 11 keys, everything else is 404. Mini App tab 'Задачи' (status and pause, new task form, task list with scopes, settings form, assistant log). 68 API tests, `node --check` in the suite, and a real browser run against a throwaway server: create, edit, snooze, complete, 409 on a repeated press, pause and resume, valid and invalid settings, HTML in a title stays text. Decision: the assistant log is a card on the Tasks tab, not a second tab, to avoid two tabs called 'Активность'. Known older issue, not changed: `validate_init_data` does not check `auth_date` freshness
| WI-3.7 | Directives (with goal priority) | P3 | todo | WI-1.2 | — | 2026-09-26 | |
| WI-3.8 | Commitment proposals from owner-authored messages + derived signals (off by default) | P3 | todo | WI-3.5 | — | 2026-09-26 | Bridge between pillars; contact text never creates tasks directly |
| WI-3.9 | Voice input for the assistant (dictate tasks) | P3 | blocked | WI-3.3, WI-0.1a | — | 2026-09-26 | Deferred by the owner 2026-09-26: no in-bot transcription model for now (Telegram-side voice-to-text is used); out of M1. Revisit only if that changes; routing must then precede `record_user_message` in `voice.py` |
| WI-3.10 | Export, full delete and retention of assistant data | P3 | todo | WI-3.4 | — | 2026-09-26 | Action-log pruning included |
| WI-3.11 | Backoff on ignored notifications, auto-pause, `/pause` `/resume` | P3 | done | WI-3.5 | — | 2026-09-26 | `AssistantPauseService` (`parse_pause`, pause/resume/reset, `register_followup`, auto-pause with one notice), `/pause <N>m|h|d|until HH:MM` (max 30 days; a past time means tomorrow), `/resume` (lifts both pauses, answers with the overdue list), executor hook `on_followup_sent` (once per message, so a digest counts once). Any task command, button, trigger phrase or list question resets the streak; the blocked flag is cleared by any owner update (WI-3.5). Extra: exact questions such as 'какие у меня задачи?', 'мои задачи', 'what are my tasks' (+ 'на сегодня') answer from the database instead of reaching the contact pipeline
| WI-3.12 | Task run history (recurring series, statistics) | P3 | todo | WI-3.1, WI-3.4 | — | 2026-09-26 | `assistant_task_runs` |
| WI-3.13 | Unify greetings, mood and notes with the assistant | P3 | todo | WI-0.1b | — | 2026-09-26 | Scope decided by the WI-0.1b gap table |
| WI-1.7 | Structural isolation of assistant rows (step 1 filters and guard tests; step 2 `scope` column with WI-1.4) | P1 | in-progress | WI-0.1b | — | 2026-09-27 | STEP 1 DONE (no schema change): `app/services/assistant_scope.py` (`assistant_key`, `is_assistant_key`, `ensure_contact_key`); statistics count contacts only (`recall_index_stats`, examples `global_stats`, events counts) and rosters list contacts only (`ProfileService.list_profiles`, `SettingsService.list_all_user_settings`); contact-side writes refuse assistant keys (embeddings, watermark, summary, style, facts, examples) and recall/extraction return early; the admin router rejects an assistant key as `{user_id}` (404) and as a body `user_id` (422). 32 guard tests, verified against raw row counts. STEP 2 (`scope` column + BigInteger) waits for WI-1.4
| WI-1.6 | Assistant eval sets (task parsing ru/en, memory filter) | P1 | done | WI-0.3 | — | 2026-09-26 | `app/evals/assistant_eval.py` + `scripts/run_assistant_eval.py` + `evals/assistant/task_parsing.jsonl` (181 hand-written cases: every DATE_CASES.md phrase, recurrence, DST, silent-failure and never-guess classes, triggers, list questions, pre-filter, model-output validation with fake replies, /pause grammar). Gate: overall accuracy and 100% on the critical categories; exits 1 on a regression; runs in CI without network (new step in ci.yml). Tests prove a broken rule drops the score and fails the gate, and that the dataset stays in sync with DATE_CASES.md. Memory-filter suite is deferred to WI-1.3 (the runner takes new suites)
| WI-2.3 | Per-pillar cloud budget guard and usage view | P2 | todo | WI-1.1 | — | 2026-09-26 | Uses `generation_runs` token counts |
| WI-2.4 | Local-model priority for contact drafts over assistant calls | P2 | todo | WI-1.1 | — | 2026-09-26 | Shared Ollama contention |
| WI-2.5 | SQLite hardening: WAL, busy timeout, BEGIN IMMEDIATE for leases, online backup check | P2 | done | WI-0.1a | — | 2026-09-26 | WAL + busy_timeout 30 s + synchronous NORMAL on every SQLite connection (`db.py`), pragma and two-thread contention tests, backup procedure in BASELINE §D. Deferred to WI-3.4: `BEGIN IMMEDIATE` for the lease. Dropped: "executor retries once" (there is no executor; the 30 s timeout covers it). Prod WAL state not re-checked; the pragma is persistent once the new code starts |
| WI-2.6 | Vectorized, off-loop similarity search (numpy or cached matrix) | P2 | todo | — | — | 2026-09-26 | Measured: 0.12 s/1k vectors pure Python; largest contact ~3k vectors, blocks event loop |
| WI-4.1 | Tool registry | P4 | todo | WI-3.4 | — | 2026-09-26 | Spec after M1 use |
| WI-4.2 | Consent Gate | P4 | todo | WI-4.1 | — | 2026-09-26 | BORROWED S8 |
| WI-4.3 | Read-only tools (search, fetch, notes) | P4 | todo | WI-4.2 | — | 2026-09-26 | |
| WI-5.1 | MCP bridge | P5 | todo | WI-4.2 | — | 2026-09-26 | |
| WI-5.2 | Autonomy levels 1–2 (LLM Decider) | P5 | todo | WI-3.5, WI-4.2 | — | 2026-09-26 | Offline eval from action log first |

## Change log

- 2026-09-26: backlog created; DOC-1, DOC-2 completed.
- 2026-09-26: second readiness review (verdict READY WITH FIXES) applied (DOC-6): lease token
  and 0-row discard for callbacks during a send, recurring give-up sets the next occurrence,
  storm digest transition and digest selector, `assistant_blocked` flag, pending-input state,
  `AssistantSettings`/`Clock` in WI-3.1, working migration-test recipe, voice `off` ordering,
  settings API whitelist, WI-1.1 moved to M2, WI-2.5 into M1, stale ADR range and dependency
  mismatches fixed. Production DB verified: SQLite.
- 2026-09-26: independent readiness review (verdict NOT READY) applied (DOC-5): task state
  machine in ARCHITECTURE 5.2, DATE_CASES.md, trigger-based routing decision, UTC text format,
  BigInteger ids, group-wise provider inheritance, M1 re-scoped (WI-0.1a, WI-3.14, WI-3.3
  trigger-only, WI-3.9 blocked), `assistant_task_runs` moved out of WI-3.1.
- 2026-09-26: docs cleanup and date-library decision (DOC-4): ADR 0004 accepted; assistant
  memory ADR renumbered to 0005; obsolete docs removed.
- 2026-09-26: plan review applied (DOC-3): docs corrected; M1 trimmed; added WI-1.6, WI-2.3,
  WI-2.4, WI-3.9 … WI-3.13; WI-3.8 redefined as commitment proposals; voice moved from P5 to P3.
