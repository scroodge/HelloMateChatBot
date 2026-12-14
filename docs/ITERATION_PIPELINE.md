# HelloMate iteration pipeline

Use this workflow for each feature iteration. It keeps the local worktree,
production host, documentation, and agent memory aligned.

## 1. Recover context

Before changing code, search agent memory for the project topic, deployment
host, recent rollout, and known production caveats.

```text
memory_smart_search("HelloMate <feature>, Contabo deployment, production")
```

Inspect the current worktree and recent commit:

```bash
git status --short
git log -3 --oneline
```

## 2. Implement and verify locally

Keep unrelated user changes untouched. Run focused tests first, then the full
suite and static checks used by CI:

```bash
pytest -q
ruff check app tests scripts
python -m compileall -q app scripts
```

For Mini App changes, also run the repository JavaScript syntax check when
available. Add or update tests for each new state and failure path.

## 3. Commit and push

The owner pushes the verified commit to `origin/main`. Record the commit SHA
before deployment:

```bash
git log -1 --oneline
```

## 4. Deploy to Contabo

Production lives at `/opt/hellomate` on the `contabo` SSH host. First inspect
the remote state. Do not reset or overwrite local production-only files.

```bash
ssh -o BatchMode=yes contabo 'cd /opt/hellomate && git status --short && git log -1 --oneline && docker compose ps'
```

Deploy with a fast-forward-only pull and rebuild:

```bash
ssh -o BatchMode=yes contabo 'cd /opt/hellomate && git pull --ff-only && docker compose up -d --build'
```

If the pull is not fast-forwardable or local changes conflict, stop and inspect
the diff. Never use `git reset --hard` in production without explicit approval.

## 5. Verify production

Confirm the expected commit, running container, Mini App HTTP response, auth
boundary, and recent startup errors:

```bash
ssh -o BatchMode=yes contabo 'cd /opt/hellomate && git log -1 --oneline && docker compose ps && curl -fsS -o /dev/null -w "%{http_code}\\n" http://127.0.0.1:8080/ && curl -sS -o /dev/null -w "%{http_code}\\n" http://127.0.0.1:8080/api/admin/suggestions && docker compose logs --since=2m --tail=120 hellomate'
```

Expected results are: the deployed commit SHA, an `Up` container, HTTP `200`
for `/`, and HTTP `401` for the admin endpoint without Telegram init data.

## 6. Close the iteration

Update the relevant phase document with the feature, tests, deployment SHA,
and verification results. Save the durable operational lesson to agent memory:

```text
memory_save(
  "HelloMate: <feature> deployed to Contabo /opt/hellomate at commit <sha>; verification: <results>. Next iterations use this pipeline and preserve remote production-only changes.",
  concepts="hellomate-deployment,contabo-production,iteration-pipeline,production-verification"
)
```

## 2026-12-14 deployment

Deployed `e1c910b` with HM-CHAT-03 (memory freshness). The full suite passed
locally (1 490 tests) and the offline Eval Lab gate stayed green. No background
job was running before the rebuild this time, so nothing was interrupted.
Migration `f1e2d3c4b5a6` created `memory_refresh_state` on startup; the
database reached head with 38 836 conversation messages intact, and the
existing summaries and their dates were untouched. After the rebuild the
container was `Up`, `/` returned HTTP 200, `/api/admin/users/<id>` returned
HTTP 401 without init data, and the served Mini App contained the
`memory-health` element.

## 2026-12-13 deployment

Deployed `d30e5ee` with the contact plan work: explicit contact approval, the
durable draft pipeline, and the Mini App gift advisor. All 1 463 tests passed
locally, the offline Eval Lab gate reported 50/50, and the assistant eval
passed. Production started from `16dbf43cff97`, so migrations
`2ab6e7dc9f01` (contact access) and `b7c1d2e3f4a5` (gift analyses) ran on
startup; the database reached head with 38 379 conversation messages intact.
The production database was backed up to
`data/hellomate.db.bak.20261213_105241` before the rebuild.

After the rebuild the container reported zero restarts, the bot and API
started cleanly, `/` returned HTTP 200, `/api/admin/suggestions` and
`/api/admin/users/<id>/gift-ideas` returned HTTP 401 without Telegram init
data, and the served Mini App contained the `Подарки` tab. Production-only
changes (`update.sh` edit, `docker-compose.override.yml`, `.env.bak.*`) were
preserved.

Later the same day the rollout continued with follow-up commits, each rebuilt
and verified the same way (container `Up`, `/` 200, admin routes 401 without
init data):

| Commit | Change |
| --- | --- |
| `468a523` | Per-request output budget; the gift answer was cut at 512 tokens |
| `33584be` | `DELETE /admin/users/<id>/contact` and explicit delete/remove buttons |
| `3310695`, `c5bc13b`, `4a8b627`, `a7f76a3` | Gift analysis reads the whole history in concurrent chunks, with a larger budget, a shorter retry and a JSON repair |
| `587d788` | Incremental re-runs; migration `e7f8a9b0c1d2` adds `signals`/`signals_max_id` |

Final state after `587d788`: Alembic head `e7f8a9b0c1d2`, gift analysis stored
signals for the six-month history (15 724 messages), a re-run with no new
messages made zero extraction calls and finished in about 22 seconds. A deploy
restart during a running gift job kills it mid-flight; the job is reclaimed
after the 900-second lease and finishes on the new code, so avoid deploying
while an owner-triggered analysis is running.

## 2026-12-07 deployment

Deployed `d793de5` with the Mini App controls for selecting the Ollama chat
model and support for reasoning options. All 40 focused tests for the model
settings, admin API, and LLM providers passed. After the rebuild, the container
reported zero restarts and the logs confirmed that the bot and API started.
The Mini App returned HTTP 200. The suggestions and model settings endpoints
returned HTTP 401 without Telegram init data.

## Previous rollout: processing status

The Mini App now exposes transient contact-reply states `queued`, `generating`,
and `failed`. The status is shared between the Telegram handler and API
in-process, while completed suggestions remain durable in the existing
database. The deployed implementation is commit `7c632b5` (2026-07-21).
