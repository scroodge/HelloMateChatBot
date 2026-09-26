# Baseline facts

Status: in progress. Sections A–E (WI-0.1a, 2026-09-26) and F (WI-0.3) are written; the
provider check (WI-0.2) is still to come. References are `file:line` at the time of writing.

**Important context:** an owner "assistant profile" mode already exists (persona chat with an
isolated memory). It is the base the new assistant extends, not a new feature.
`app/services/assistant_service.py:30` keys the thread by `-(10_000_000_000_000 + profile_id)`
(`:63-65`), so a profile's history lives in `conversation_messages` under a negative `user_id`.

## A. Isolation audit (negative assistant keys)

Everything below reads tables that can contain the assistant's negative keys.

| Where | Query | Includes assistant rows? | Action |
|---|---|---|---|
| `app/database/repositories/memory.py:486-495` `recall_index_stats` | `count(distinct user_id)` over `conversation_message_embeddings`; shown at `app/api/admin_routes.py:1308` as "indexed contacts" | Yes, if assistant messages are embedded | Filter to `user_id > 0` or use a scope column (WI-0.1b) |
| `app/database/repositories/examples.py:126-133` | `count(distinct user_id)` over `contact_examples` | No today (examples are contact-only), but unguarded | Add a guard when touching |
| `app/database/repositories/events.py:43-70` `count_by_type`, `counts_per_user`, `type_counts` | Global counts by type or user | Only if a service records an event with an assistant key; `event_service.record` is called with contact ids only (`app/handlers/incoming.py:162,248,266`) | Keep assistant events off `events`, or filter |
| `app/api/admin_routes.py:558-560` `list_users` | Roster = profiles ∪ settings, minus admins | No: built from profiles and settings, not from messages | None |
| `app/database/repositories/memory.py:128-279` message reads | All filtered by `user_id == <key>` | Isolated by key | None |
| `app/database/schema.py` `user_id` columns (e.g. `:28`, `:90`, `:160`) | `Integer`, not `BigInteger` | The key `-1.0e13` overflows int4 on PostgreSQL | Fine on SQLite; on PostgreSQL every table storing these keys needs `BigInteger` (see D) |

Not yet audited (WI-0.1b will cover): `summary_service`, `recall_service`, `rag_service`,
`contact_facts_service`, the other admin statistics near `app/api/admin_routes.py:1308`, and the learning and shadow-review
jobs. Isolation is by convention (negative key), not by a structural scope column.

## B. Time facts

- **Timestamp columns are `Text` with mixed formats.** Aware ISO (`datetime.now().astimezone()
  .isoformat()`, e.g. `+03:00` offset) is used by `memory_service.py:61,88,161,186`,
  `facts.py:71`, `suggestions.py:66`, `assistant.py:75`, `background_jobs.py:59` and others.
  Naive local ISO (`datetime.now().isoformat()`) is used by `app/database/util.py:16` `now_iso()`
  (events, `updated_at` columns) and `memory.py:438`.
- Consequence: text comparison such as `created_at >= since.isoformat()`
  (`events.py:45`, `memory.py:230`) mixes naive and aware strings. This is only safe while the
  server timezone never changes. The ARCHITECTURE §4 UTC text format for task tables is therefore
  a new convention; do not reuse `now_iso()` for tasks.
- **Timezone:** `TIMEZONE` env, default `Europe/Minsk`, is validated at startup with `ZoneInfo`
  (`app/config.py:104-108`). `ProfileService.effective_timezone`
  (`app/services/profile_service.py:70-76`) returns `timezone_override` or the default, with no
  validation of the override. **Nothing in `app/` writes `timezone_override`** (no setter, no
  command), so today it is always the default. WI-3.x needs a validated per-owner timezone setter.
- `app/handlers/commands.py:116` and `app/api/routes.py:48` are the only readers.

## C. Routing facts

Handler registration is in `app/main.py:253-306`, all in the default group, first match wins:

1. Commands (`/start` … `/assistant`), `private_chat` filter (`:253-296`).
2. `CallbackQueryHandler(callback_router)` (`:297`).
3. Business handlers when enabled (`:299-301`).
4. `private_text_message` for `private_chat & TEXT & ~COMMAND` (`:303-305`).
5. `private_voice_message` for `private_chat & VOICE` (`:306`).

`app/handlers/messages.py:19-68` `private_text_message` order: chat type, user present, skip
business updates (`:26`), then **owner assistant branch** (`:35-47`: admin, `AssistantService`
active, non-empty text → `assistant_service.reply`, return), then the contact pipeline
(`handle_incoming_text`, `:60`). The exact spot for the task-trigger check is **between `:26` and
`:35`**, before both branches. It must be owner-only (`is_admin`), and non-matching text must fall
through unchanged.

`app/handlers/voice.py:17-64`: there is **no owner or assistant branch**. A voice note from the
owner goes straight into the contact pipeline: reply mode resolution (`:37-42`), transcription
(`:47`), then `memory_service.record_user_message(user_id, transcription)` (`:49`), then draft or
reply. For M1 voice tasks the trigger check must run **after transcription and before `:49`**,
and the `off` mode return at `:41-42` must not swallow an owner's task voice note.

`app/handlers/callbacks.py:11-19`: `callback_router` dispatches only `mood:` prefixes; a new
`task:` prefix needs one more branch, and the router registration at `main.py:297` is unfiltered.

## D. Database backend

- Production runs **SQLite** (checked read-only on 2026-09-26; no infrastructure details kept
  here). The engine is built without any pragma: `app/database/db.py:80-85` passes only
  `check_same_thread=False` and `pool_pre_ping=True`. **No WAL, no `busy_timeout`, no
  `synchronous`** were set at the time of the audit (SQLite defaults: rollback journal, Python's
  driver default wait of 5 s). **WI-2.5 (done 2026-09-26)** now sets `journal_mode=WAL`,
  `busy_timeout=30000` and `synchronous=NORMAL` on every SQLite connection. Alembic's own
  engine (`alembic/env.py`) does not apply them; WAL persists in the file, the wait falls back
  to the driver default.
- Schema is created from `schema.py` on a fresh DB and stamped at head; existing DBs run
  `alembic upgrade head` at start (`db.py:98+`). Current head: `99aabbccdde0`.
- PostgreSQL is supported by the code (`pg_insert`, `psycopg`) but not the deployment target.
  If ever used, `user_id` columns are `Integer` (int4) and cannot store assistant keys such as
  `-10000000000001`; new tables must use `BigInteger` as the spec says.

### SQLite backups (WI-2.5)

Since WI-2.5 every SQLite connection runs in WAL mode (`app/database/db.py`), so the database is
the `.db` file **plus** `-wal` and `-shm` side files. A plain `cp` of the `.db` file alone can
miss committed data. Take backups with SQLite's online backup, which is safe while the bot runs:

```
sqlite3 /path/to/hellomate.db ".backup '/path/to/backup/hellomate-$(date +%F).db'"
```

If `sqlite3` is not on the host, run the same call through Python inside the container
(`sqlite3.connect(src).backup(sqlite3.connect(dst))`). Restore by stopping the bot and replacing
the `.db` file, removing stale `-wal` and `-shm` files. The repo has no backup automation; the
schedule and storage location are an operator decision and stay out of the repo.

## E. Voice transcription

- `ReplyService.transcribe_voice` (`app/services/reply_service.py:653-658`) calls
  `provider.transcribe(audio_bytes)` or raises `RuntimeError`.
- `OpenAIProvider.transcribe` (`app/services/llm/openai_provider.py:100-115`) posts to
  `{base_url}/v1/audio/transcriptions` with model `whisper-1` and requires `LLM_API_KEY`.
  This is OpenAI's endpoint; **OpenRouter does not expose it**, so voice fails when the OpenAI
  provider points at OpenRouter.
- `OllamaProvider.transcribe` (`app/services/llm/ollama_provider.py:73-83`) posts to
  `{base_url}/api/transcribe`. **This endpoint is not verified**: Ollama's public API has no
  transcription route as far as we know. Treat Ollama voice as unproven.
- Neither `AnthropicProvider` (planned, assistant-only) nor any local model path exists.
  Conclusion: WI-3.9 (voice tasks) needs either a verified provider endpoint or a local model
  (e.g. `faster-whisper`, not installed). It stays gated behind the M1 verification step.

### Owner answers (2026-09-26)

1. Transcription: none in the bot. The owner uses Telegram's own voice-to-text, so **WI-3.9 is
   deferred and out of M1**; `faster-whisper` is not needed. The existing `voice.py` contact path
   is unchanged.
2. Production has a local Ollama-style chat model and a `bge-m3` embedding model configured
   through `LLM_MODEL` and `LLM_EMBEDDING_MODEL` (exact names are kept in private memory, not
   here). M1 makes no LLM call; WI-1.1 (M2) must keep this group working unchanged.

Still open: should the owner's voice notes keep feeding the contact pipeline? Only relevant if
WI-3.9 is revived.

## G. Provider compatibility (WI-0.2)

`OpenAIProvider.generate` posts to `{base_url}/v1/chat/completions` with header
`Authorization: Bearer <key>` (`app/services/llm/openai_provider.py:69-72`); a trailing slash on
the base URL is stripped (`:37`). **The OpenRouter base URL is therefore
`https://openrouter.ai/api`**, giving `https://openrouter.ai/api/v1/chat/completions`.
Only first-party `https://api.openai.com` with a `gpt-5*` model switches to
`max_completion_tokens` (`:23`); OpenRouter keeps `max_tokens`, `temperature` and `stop`.

Covered by `tests/test_llm_providers.py::test_openai_provider_openrouter_base_url` (URL, headers,
payload shape; mocks `httpx.AsyncClient`). Not verified with a live call: that needs the owner's
authorization and key. Contact stop sequences (`_STOP`, `:12`) are still sent on every call; not
sending them on assistant calls belongs to WI-1.1.

## F. Baseline runs (WI-0.3, 2026-09-26)

Environment: the baseline was taken on a local Python 3.10.13 `.venv`; Dockerfile, CI and the
project target (ruff/black `py312`) use Python 3.12, and the `.venv` was recreated on 3.12 on 2026-09-26.

| Check | Result |
|---|---|
| `.venv/bin/python -m pytest -q` | 310 tests, all passed (one starlette/httpx deprecation warning) |
| Eval Lab fixture gate (`scripts/run_eval.py --dataset evals/datasets/regression.jsonl --provider fixture`) | 50/50 passed, 0 hard failures, mean soft score 1.000 |
| `ruff check .` (local ruff 0.15.17) | 25 errors, 13 auto-fixable: import order and E501 in `alembic/versions/*` and `.claude/preview_server.py` |
| `black --check .` (local black 25.12.0) | 40 of 187 files would be reformatted |

The lint results are pre-existing. They were measured with ruff 0.15.17 / black 25.12.0 on Python 3.10 and
re-measured on 2026-09-26 in a Python 3.12 environment built from `requirements.txt` (ruff 0.16.9,
black 25.12.0): the same 25 ruff errors and 40 black files. So this is existing debt, not version
drift; CI runs `ruff check .` and `black --check .` on the whole tree, so check whether CI is red
before assuming otherwise. Do not mass-reformat in an assistant PR; check only changed files
(never run `ruff --fix` on a directory: it edits unrelated files).

## Tools check (2026-09-26)

Present: `.venv` (pytest, ruff, black, alembic; alembic head `99aabbccdde0`), `gh` (logged in),
`uv`, `docker`, `node`, `sqz`.
Not yet installed in `.venv` (needed later, not in Phase 0): `dateparser~=1.4` (WI-3.2, ADR 0004),
nothing else planned: voice (WI-3.9) is deferred, so no transcription library is needed.

## H. Memory gap table (WI-0.1b, 2026-09-27)

Read for this table: `memory_service`, `contact_facts_service`, `summary_service`,
`recall_service`, `rag_service`, `embedding_service`, `reply_service`, `assistant_service`,
`incoming.py`, `/remember`, mood, greeting rules, weather, and the schema. References are
`file:line` at the time of writing. Decisions are recorded in
[ADR 0005](../adr/0005-assistant-memory-storage.md).

### H1. What exists and whether the assistant uses it

| Component | Storage and key | Written by | Read by | Used in assistant chat? |
|---|---|---|---|---|
| Recent window | `conversation_messages`, `user_id` = contact id (assistant: negative profile key) | `memory_service.record_*` (`app/services/memory_service.py:23-65`) | `as_chat_messages` (`:221`) | **Yes**, the only memory the assistant has (`assistant_service.py:150-156`, window of 20) |
| Conversation summary | `conversation_summaries` per `user_id` | `SummaryService.schedule_refresh`, called only from `handlers/incoming.py:166` | contact reply prompts | **No** (assistant threads are never summarized; older turns are lost after the window) |
| Contact facts | `contact_facts` (+ `_history`, `_meta`) keyed `(user_id, key)`, fixed key set plus owner categories (`schema.py:186-225`) | LLM extraction every N messages (`contact_facts_service.py:500-570`, confidence 0.6, unconfirmed), owner edits in the Mini App | contact reply prompts | **No** (contact-only by design) |
| Message recall | `conversation_message_embeddings` per `user_id`, user messages only, watermark in `recall_index_meta` (`schema.py:412-427`) | `RecallService.maybe_index`, scheduled only from `incoming.py:174` | `RecallService.retrieve` (`recall_service.py:107-166`) | **No** (assistant messages are never embedded) |
| Notes | `documents` + `document_chunks` keyed by the caller's Telegram id (`schema.py:131-150`) | `/remember` (`handlers/commands.py:150-168`, `rag_service.remember`) | `rag_service.retrieve_context` from `reply_service.py:391` (contact pipeline, keyed by the *sender's* id) | **No.** They surface only when the owner writes outside assistant mode, because then the owner is treated as a contact with the same id |
| Style profile, few-shot examples | per contact / per owner scope | style and example services | contact reply prompts | No |
| Mood entries | `mood_entries` (`/mood`, `/moodhistory`) | `MoodService` | `reply_service.py:387` latest mood | No |
| Weather | Open-Meteo, no storage | on demand | `reply_service.py:394` when the message asks about weather | No |
| Greeting rules and schedules | `user_greeting_rules`, hourly job | owner commands | `jobs/greeting_jobs.py` | No (contacts only) |

### H2. Borrowed ideas (BORROWED_SOLUTIONS S1-S12)

| Idea | Status | Evidence | Work item |
|---|---|---|---|
| Write-time memory filter (rules + LLM evaluator) | **missing** for the assistant; **partial** for contacts (extraction runs on an interval over the last window, not per message) | `contact_facts_service.py:500-527` | WI-1.3 |
| Similarity dedup and recall-time conflict resolution | **missing.** Contact facts overwrite by key with a history row; multi-values are merged case-insensitively, capped at 15 (`contact_facts_service.py:406-452`), no embeddings involved | same | WI-1.3 (own table, dedup at 0.85 within a category) |
| Permanent vs transient facts, cap-based eviction | **missing** | no such field in `contact_facts` | WI-1.3 |
| Source priority (`user_confirmed` > `observed` > `auto_captured`) | **partial:** `owner_confirmed` boolean and `confidence` exist on contact facts | `schema.py:186-201` | WI-1.3 |
| History search and expand | **partial:** semantic recall of past *user* messages is injected automatically; there is no owner-facing search and no expand; the Mini App history tab pages through messages | `recall_service.py`, `admin_routes.py` `/users/{id}/messages` | WI-1.4 |
| Re-embed command and job | **partial:** incremental indexing with a watermark; `/admin/users/{id}/memory/rebuild` rebuilds facts and summary only. **No re-embed after an embedding model change, and vectors carry no model id** | `admin_routes.py:999-1027`, `schema.py:412-427` | WI-2.2 (adds `embedding_model`) |
| Diagnostics | **exists** since WI-2.1: `/status`, `/repair` | `assistant_diagnostics.py` | done |
| Context compilation for the assistant | **partial:** contacts have a rich, versioned prompt path; `AssistantService.reply` builds persona + window inline | `reply_service.py:387-460`, `assistant_service.py:150-156` | WI-1.2 |
| `/remember` notes in assistant chat | **missing** (see H1) | | WI-1.3 bridge |
| Mood, greetings, weather for the assistant | **missing** | | WI-3.13 |

### H3. Findings that change the plan

1. **Silent stale vectors.** `cosine_similarity` returns -1.0 when dimensions differ
   (`embedding_service.py:80-81`), so switching to an embedding model of another size makes recall
   silently return nothing; a model of the *same* size gives meaningless scores with no error.
   Nothing records which model produced a vector. WI-2.2 must add `embedding_model` and detect it.
2. **No assistant row is embedded today.** `schedule_index`, `schedule_extraction` and
   `schedule_refresh` are called only from the contact path, so `recall_index_stats` (which counts
   distinct `user_id`, BASELINE A) cannot include an assistant key yet. That changes the moment
   assistant history gets indexed (WI-1.4), so isolation must be structural before then (WI-1.7).
3. **`/remember` is invisible to the assistant** and only works for the owner by accident of the
   owner being a "contact" with the same id. The assistant needs its own note path (ADR 0005).
4. **Retrieval cost.** Both `RAGService` and `RecallService` load every vector of a user and score
   in pure Python (about 0.12 s per 1,000 vectors, blocking the loop). Fine for a few hundred
   assistant memories in `asyncio.to_thread`; WI-2.6 makes it vectorized for larger sets.

### H4. Structural isolation of assistant rows

Today assistant history is separated only by a convention: a negative key
`-(10_000_000_000_000 + profile_id)` in `conversation_messages` (`assistant_service.py:30,63-65`).
Proposal (work item WI-1.7): step 1 (no schema change) filters every statistic, roster, export and
recall query to positive ids and adds guard tests; step 2 (together with WI-1.4, when assistant
messages are first embedded) adds a `scope` column (`contact` | `assistant`) with an index and
widens `user_id` to `BigInteger` for a future PostgreSQL move. New assistant tables (`assistant_tasks`,
`assistant_action_log`, `assistant_memories`) are separate by construction and keyed by `owner_id`.

### Owner answers (memory, 2026-09-27)

1. Memory is **shared** by all assistant profiles of the owner.
2. Automatic capture is **on from the start**; the assistant decides by itself what to remember. Because
   of that WI-1.3 also ships the safeguards (a visible "Запомнил" note with a forget button, `/memory`,
   and a memory eval suite that must pass first).
3. `/remember` and an explicit "запомни ..." in an active assistant chat write permanent memories
   (the strongest source); everywhere else `/remember` is unchanged.
