# AGENTS.md

Shared instructions for coding agents working in HelloMate. Read this file first;
`CLAUDE.md` points here so the project rules have one source of truth.

## Product and invariants

HelloMate is an owner-controlled Telegram Business companion with a FastAPI Mini
App. Contact replies are private drafts in the Suggest Inbox. Supported contact
modes are `suggest` and `off`; legacy `auto` settings resolve to `suggest`.
This applies to Business chats and ordinary direct contact chats. The owner-only
`/assistant` flow may reply directly and has separate profile-scoped memory.
Do not restore automatic contact sending from old README examples or phase plans.

HelloMate is being developed as two pillars: the contact companion and an owner-only
personal assistant (tasks, follow-up heartbeat, memory, later tools). Read
`docs/adr/0001-0004`, `docs/assistant/ARCHITECTURE.md` and
`docs/assistant/IMPLEMENTATION_SPEC.md` before assistant work. These are design
documents; verify actual behavior in code before treating a capability as shipped.
Assistant rules: proactive messages go to the owner only; assistant code must not read
contact message text (only explicit derived signals; commitment proposals are extracted on
the contact side from owner-authored messages and reach the assistant only after owner
approval); tasks are owner-level and per owner (`admin_user_ids` is a set); use
`ProfileService.effective_timezone` for time; anything that sends a Telegram message runs
in the bot's event loop (JobQueue), not in the API thread's worker; render task/memory
text in the Mini App only through `escHtml`.

- Contact memory is keyed by the contact's `user_id`, not the owner's ID.
- Genuine owner messages use `authored_by="owner"`; generated drafts must not
  become genuine owner messages or teach owner style implicitly.
- Preserve explicit approval for learning proposals and model promotion.
  Shadow decisions and candidate evaluations are not production switches.
- Read `CONTEXT.md` for product vocabulary. It describes domain intent, not proof
  that every concept is implemented. Check services and tests for actual behavior.

## Code map

- `app/main.py`: Telegram application composition and service lifecycle.
- `app/handlers/`: Telegram adapters; `incoming.py` is the shared contact pipeline.
- `app/services/`: behavior and repository protocols; keep handlers/routes thin.
- `app/services/reply_service.py`, `context_compiler.py`, `prompt_registry.py`:
  reply generation, typed context selection, and versioned prompt policy.
- `app/services/llm/`: providers, generation traces, resilience and fallback.
  Configuration is in `app/config.py`; candidate experiments have separate settings.
- `app/database/schema.py`: SQLAlchemy Core schema; `repositories/`: persistence;
  `db.py`: synchronous engine and startup provisioning. Production runs SQLite (verified
  2026-09-26); keep SQL portable to PostgreSQL, which the code supports but does not use.
- `app/api/main.py`: API composition/lifespan in a separate thread; compare its
  wiring with `app/main.py` when changing shared services.
- `app/api/admin_routes.py`: admin endpoints; `auth.py`: Telegram initData validation.
- `app/web/index.html`: Mini App with inline JavaScript, no Node build pipeline.
- `app/services/background_worker.py`: leased, retryable DB-backed jobs;
  inspect handler registration before assuming a task uses the durable queue.
- `tests/`: pytest suite; `evals/` and `scripts/run_eval.py`: offline/live evaluation.

See [task and test map](docs/agents/project-map.md) for focused entry points.

## Backlog and agent memory (mandatory)

- Plan execution is tracked in `docs/assistant/BACKLOG.md`. Read it before starting
  assistant work; update the item's status, date and note on every state change.
- Always **read** from agentmemory at task start (`memory_recall` / `memory_smart_search`
  and `memory_lesson_recall`, project `hellomate`) and always **write** to it when you
  decide, finish or discover something, and when a backlog item changes state
  (`memory_save`; reusable lessons via `memory_lesson_save`).
- The repository is public: agentmemory and the private memory directory hold anything
  sensitive; never copy secrets, infrastructure details or owner ids into the repo.
- Borrowed designs from Syne (Apache-2.0) and Mitra (no license: ideas only) are recorded
  in `docs/assistant/BORROWED_SOLUTIONS.md`; log any copied code there and follow its rules.

## Development and verification

Use Python 3.12 and `.venv/bin/python` from the repository root. Dependencies are
in `requirements.txt`; formatter/linter settings are in `pyproject.toml`.
Run focused tests during development. Before a code handoff, run applicable CI
checks from `.github/workflows/ci.yml` and report pre-existing failures separately:

```bash
.venv/bin/python -m ruff check .
.venv/bin/python -m black --check .
.venv/bin/python -m pytest
```

For documentation/skill-only edits, validate links, skill frontmatter and diff;
application tests are optional unless needed to verify a factual claim.
For Mini App edits, syntax-check extracted inline scripts with `node --check` and
check the affected UI flow. Do not introduce React/npm tooling for routine UI work.
Bot translations are in `app/i18n/locales/{ru,en}.json`; keep keys aligned and
follow the Mini App's existing translation mechanism for its inline strings.

Schema changes require an Alembic revision chained to the current head and an
upgrade test from the previous schema with representative data. Fresh database
`create_all` tests alone do not exercise migrations. Use SQLite batch operations
where needed; keep SQL portable. See the `hellomate-migrations` skill.

## Privacy and external actions

This is a public repository containing software for private conversations.
Never commit real chats, owner IDs, tokens, private infrastructure addresses,
owner-approved eval cases, or private reports. Use synthetic fixtures and
placeholder IDs such as `100000001`. Do not print `.env` or credentials.
Prefer local inference for contact data; a provider/fallback change can move that
data elsewhere. Live inference requires the authorization described in the Eval gate.
Changing an embedding model requires rebuilding incompatible recall/RAG vectors.

Preserve unrelated worktree changes. Commit/push only when asked; retain the
`Co-Authored-By` convention when making a requested commit. Deployment is a
separate authorized operation; consult `docs/ITERATION_PIPELINE.md` then verify
actual runtime state rather than treating a phase plan as deployment evidence.

## Agent skills and project references

Load skills only for the task they cover:

- `.agents/skills/hellomate-replies/SKILL.md`: reply/context/provider/routing changes.
- `.agents/skills/hellomate-migrations/SKILL.md`: schema and migration changes.
- `.agents/skills/fastapi-python/SKILL.md`: this project's FastAPI/Mini App API work.
- Other installed skills remain available for explicit or relevant workflows;
  their presence does not make TypeScript, React, Supabase or Redis part of this app.

Skill sources live in `.agents/skills/`; `.claude/skills/` uses links to those sources.
Keep local adaptations there, without rewriting unrelated imported skills.
Issue tracker: `docs/agents/issue-tracker.md`; labels: `docs/agents/triage-labels.md`;
domain documentation: `docs/agents/domain.md` and `CONTEXT.md`.

<!-- BEGIN sqz-agents-guidance (auto-installed by sqz init; remove this block to disable) -->

## sqz — Token-Optimized CLI Output

When running shell commands whose output may be long (directory listings,
git log/diff, test runners, build logs, `docker ps`, `kubectl get`, etc.),
pipe the output through `sqz compress` to reduce token consumption.

`sqz` is a stdin-to-stdout compressor, not a command wrapper. The correct
usage is to pipe the command's output into `sqz compress`:

```bash
# Instead of:     Use:
git status        git status 2>&1 | /usr/local/bin/sqz compress
cargo test        cargo test 2>&1 | /usr/local/bin/sqz compress
git log -10       git log -10 2>&1 | /usr/local/bin/sqz compress
docker ps         docker ps 2>&1 | /usr/local/bin/sqz compress
ls -la            ls -la 2>&1 | /usr/local/bin/sqz compress
```

The `2>&1` captures stderr too, which is useful for commands like `cargo
test` where diagnostics go to stderr. `sqz compress` filters and compresses
the combined output while preserving filenames, paths, and identifiers.
It typically saves 60-90% tokens on verbose commands.

Do NOT pipe output for:
- Interactive commands (`vim`, `ssh`, `python`, REPLs)
- Compound commands with shell operators (`cmd && other`, `cmd > file.txt`,
  `cmd; other`) — run those directly
- Short commands whose output is already a few lines

If `sqz` is not on PATH, run commands normally.

The `sqz-mcp` MCP server is also available — Codex reads it from
`~/.codex/config.toml` under `[mcp_servers.sqz]`. It exposes three
tools: `compress` (the default pipeline), `passthrough` (return text
unchanged — the escape hatch below), and `expand` (resolve a
`§ref:HASH§` token back to the original bytes).

## Escape hatch — when sqz output confuses you

If you see a `§ref:HASH§` token and can't parse it, or compressed
output is leading you to make lots of small retries instead of one
big request, use one of these:

- **`/usr/local/bin/sqz expand <prefix>`** — resolve a dedup ref back to the
  original bytes. Accepts bare hex (`sqz expand a1b2c3d4`) or the full
  token pasted verbatim (`sqz expand §ref:a1b2c3d4§`).
- **`SQZ_NO_DEDUP=1`** — set this env var for one command to disable
  dedup: `SQZ_NO_DEDUP=1 git status 2>&1 | sqz compress`. You'll get
  the full compressed output with no `§ref:…§` tokens.
- **`--no-cache`** — same opt-out as a CLI flag:
  `git status 2>&1 | sqz compress --no-cache`.

If you're using the MCP server, the `passthrough` tool returns raw
text and the `expand` tool resolves refs — call them when you need
data sqz hasn't touched.

<!-- END sqz-agents-guidance -->

## Phase 19 — Eval Lab gate

Before an agent changes reply prompts, prompt assembly/context, reply sanitizing,
LLM provider/model configuration, or related safety behavior, it must run the
offline Eval Lab regression gate:

```bash
python scripts/run_eval.py \
  --dataset evals/datasets/regression.jsonl \
  --provider fixture \
  --output-json /tmp/hellomate-eval.json \
  --output-report /tmp/hellomate-eval.md
```

The command must exit successfully. Inspect and report any hard failure; do not
weaken the regression dataset or its thresholds to make a candidate pass.

For an intentional prompt/provider/model comparison, follow
[`docs/EVAL_LAB_AGENT_RUNBOOK.md`](docs/EVAL_LAB_AGENT_RUNBOOK.md). Live runs
may use credentials and model capacity, so an agent must run them only when the
user asks for the comparison or explicitly authorizes it. Never commit
owner-approved cases or files from `evals/owner_approved/` or `evals/reports/`.
