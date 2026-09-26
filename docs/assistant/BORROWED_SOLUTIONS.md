# Borrowed solutions: Syne and Mitra

Status: research record, 2026-09-26. Every item is labeled **[source]** when the
mechanism was verified by reading the reference source code, or **[README]** when it is
known only from the README and must be verified before implementation. WI-0.5 (2026-09-26) verified S9–S12 and M6 against Syne @993ed27 and Mitra @eb870e3; no **[README]** items remain for Phases 1–5.
Reference repositories: `riyogarta/syne`, `bipulluitel/mitra-ai-assistant`.

## 1. Licensing and attribution

| Repo | License (verified) | What we may do |
|---|---|---|
| Syne | Apache-2.0 (the `LICENSE` file is the standard text, copyright Riyogarta Pratikto; the GitHub API reports "NOASSERTION", so an earlier note calling it "Other" was wrong) | Reuse code with attribution: keep copyright/license notices in copied files, add a `NOTICE` entry, mark modified files. |
| Mitra | None (no license file) — all rights reserved by default | **Ideas only.** Do not copy code or prompts verbatim. |

Practical stance: Syne's code is asyncpg/PostgreSQL/pgvector-only; HelloMate uses
synchronous SQLAlchemy Core on SQLite and PostgreSQL. Direct code reuse is therefore
rarely possible; we reimplement the **algorithms**. If any Syne code or prompt text is
copied, follow the Apache rules above and record it in this file (section 5).

## 2. Solutions we take

| # | Solution | Evidence | HelloMate adaptation | Work item |
|---|---|---|---|---|
| S1 | **Write-time memory filter, layer 1 (rules).** Skip: technical/debug keywords, messages shorter than 5 chars, greeting/ack words, messages starting with question/filler words under 80 chars, any message with "?" under 80 chars. **Explicit-remember regex bypasses the filter** ("remember this", "don't forget"…). | [source] `syne/memory/evaluator.py` | ru+en keyword and pattern lists; keep the explicit-remember bypass; add assistant-specific skips (task/reminder phrases go to Tasks, not memory). | WI-1.3 |
| S2 | **Write-time filter, layer 2 (LLM evaluator).** One-line output `SKIP` or `STORE\|category\|importance\|content`; categories fact, preference, event, lesson, decision, health, relationship, config; importance 0.3–0.9. The prompt's DO-NOT-STORE list includes: questions without new info, transient info, assistant suggestions (store only what the **user** confirms), commands to the assistant, task requests, scheduler/cron details ("belong in the scheduler"), bug reports and failure narratives, self-critique, frustration. | [source] `evaluator.py` `EVALUATE_PROMPT` | Rewrite the prompt in our own words; local model only; parse strictly and treat any parse failure as SKIP; add "reminders and to-dos belong in Tasks". | WI-1.3 |
| S3 | **Append-only writes + dedup at similarity ≥ 0.85.** A store never overwrites. Same-category namespace guard: collisions only count within one category. Immutable categories are never touched. In-place edits go through an explicit, consent-gated update. | [source] `syne/memory/engine.py` `store_if_new` (comments explain that write-time overwrite destroyed a corpus row) | Insert unless ≥ 0.85 duplicate in the same category; edits via `/assistant memory edit` with confirmation. **Replaces the earlier "0.70–0.84 updates existing" design** taken from Syne's README, which no longer matches its code. | WI-1.3 |
| S4 | **Conflict resolution at recall time.** Same category, both similarity to the query > 0.5, contents differ → the higher-priority source wins, ties go to the newer row; results get `authoritative` / `conflicted` flags (+ `conflicts_with`) so the LLM receives structured metadata. | [source] `engine.py` `_detect_conflicts` | Implement in `assistant_memory_service.recall`; show flagged facts to the context compiler with a "may be outdated" marker. | WI-1.3 |
| S5 | **Source priority** `user_confirmed` (3) > `observed` (2) > `system`/`auto_captured` (1). | [source] `engine.py` `SOURCE_PRIORITY` | Same ranks; unknown sources rank 0 (note Syne's bug: unknown importer sources lost to everything). | WI-1.3 |
| S6 | **Recall ranking boost** `score = similarity + log2(recall_count + 1) * 0.02` (≈ +0.02 at 1 recall, +0.09 at 20). | [source] `engine.py` `recall` | Same formula, configurable weight. | WI-1.3 |
| S7 | **Permanent vs transient + cap-based eviction.** Explicit facts are permanent. Transient rows are evicted only when their count exceeds a cap, lowest `recall_count` first, then oldest; nothing is deleted just because a counter hit zero; optional auto-promotion at a high recall threshold. | [source] `engine.py` `run_decay` | Cap `assistant_memory_max_transient` (default 500). **Use Syne's own "Decay v3" idea, not v2:** v2 decrements every other row on every store/recall (O(N) writes); v3 stores `updated_at` and computes `effective_recall = recall_count − hours_since_touch × α` lazily. Better fit for SQLite/sync storage. | WI-1.3 |
| S8 | **Consent Gate mechanics.** Grants are bound to (actor, session, operation, target, content hash) so approving action A never authorizes action B; in-memory only (a restart clears grants, fail-safe); sliding TTL (default 600 s); an irreversible tool list (`ALWAYS_GATE_TOOLS`) stays gated even when the global kill switch is off; a clean owner turn skips the gate, a **tainted** turn (attachment, URL, or an untrusted tool ran) re-arms it because a Telegram button cannot be forged by injected content; non-interactive callers skip the gate because they were pre-authorized. | [source] `syne/consent.py` | Same key composition with the owner as the only actor; single-use grants by default for `high` actions (TTL optional later); always-gate list for destructive actions (delete memory, drop tasks in bulk); taint flag set by the handler when the message has attachment/URL. Note Syne's gate fails **open** on internal errors; ours must fail **closed** for `high` actions. | WI-4.2 |
| S9 | **Semantic history search + expand** over the full archive with a lean window instead of compaction. `history_search` returns 160-char previews of **user messages only** (anchors are embedded at save time; assistant/tool rows are only context, so a past assistant hallucination can never seed a result), limit ≤ 50, offset paging, filters `since`/`until`/`also_contains`/`session_id`, sort by similarity or recency. `history_expand` returns the turns around chosen anchors (defaults 2 before, 5 after; caps 20 and 40). The tool text forces the model to expand before concluding. | [source] `syne/tools/history.py` @993ed27 | Same two-primitive shape over `conversation_messages`; anchors = owner messages only; keep existing summaries as a complement. Syne's SQL is pgvector-only, so ranking runs in Python over stored embeddings as `recall_service` already does. | WI-1.4 |
| S10 | **Re-embed commands** `reembed-history` (user messages with no embedding) and `reembed-memory`: batch 50, optional `--limit` and `--sleep` throttle, resumable because only rows with a NULL embedding are selected, `--force` re-embeds everything when the embedding model or dimension changes. **`cmd_repair.py` is an install diagnostic** (pgvector, tables, ability bots, the database container), not an embedding repair, so only its check-then-`--fix` shape is reusable. | [source] `syne/cli/cmd_memory.py`, `cli/cmd_repair.py` @993ed27 | Owner Telegram commands and a durable job: select rows missing an embedding for the current model, small batches, sleep between batches, `force` when the model changes. `/status` reports counts; `/repair` fixes only safe, idempotent items. | WI-2.1, WI-2.2 |
| S11 | **Shell guard** (not adopted): three verdicts ALLOW / CONSENT / HARD_DENY; fail closed on any parse doubt; unknown binary is denied; denylist is checked before the allowlist; a compound command is judged by its weakest segment; pure module with no I/O. **URL fetch** layers: http/https only, static SSRF check (localhost, private, link-local, reserved, cloud-metadata hosts, `.local`), DNS resolved twice against rebinding, redirects disabled and each hop (max 5) re-validated, body streamed and capped (2 MB default, 5 MB hard), 15 s timeout, content-type allowlist, output labeled as untrusted data. The SSRF check itself lives in `syne/security.py` (`is_url_safe_async`), **not read**. | [source] `syne/shell_guard.py`, `syne/tools/fetch_url.py` @993ed27 | We do not adopt shell tools. Reuse the fetch layers and the three-verdict idea for the URL-fetch tool guard; write the SSRF check ourselves. | WI-4.3 |
| S12 | **Tool loop detection**: sliding window of 30 calls; hash of tool name plus sorted-JSON args, and a result hash. Detectors: generic repeat (warning at 5 identical consecutive calls, critical at 8), ping-pong between two calls (warning at 5 alternations, critical at 8), circuit breaker (critical when one call fills the whole window). Adapted by Syne from OpenClaw's TypeScript. | [source] `syne/tools/loop_detection.py` @993ed27 | Candidate for Phase 4 tool loops; the thresholds are a starting point. Reimplement (about 190 lines, pure logic). | Phase 4 |
| M1 | **Directives** of four kinds: persona, purpose, goal (with a **priority** field), standing_instruction; only active ones are used. | [source] `mitra/services/heartbeat.py` `_build_context`, `db/directives.py` | Idea only. Add `priority` for goals to `assistant_directives`. | WI-3.7 |
| M2 | **Heartbeat context assembly** in sections: directives, recent conversations (last 2 h, trimmed), active tasks, connected tools. | [source] `heartbeat.py` | Idea only. Our heartbeat is deterministic-first, but the same sections form the typed `HeartbeatContext` that a later LLM `Decider` will read. | WI-3.5 |
| M3 | **Heartbeat log** with `context_summary` (≤ 2000 chars), actions taken, duration and status `no_action` / `completed` / `error`; admin page to view it. | [source] `heartbeat.py`, `db/heartbeat_log.py` | Our `assistant_action_log` adds the rationale and per-action outcome; shown in the Activity tab. | WI-3.4, WI-3.6 |
| M4 | **Scheduler** = a fixed 1-minute tick that selects due tasks; recurring tasks via cron expressions (`croniter`) and next-run recomputation; one-off tasks complete after running. | [source] `mitra/services/scheduler.py` | Same 60 s tick. Support `daily`/`weekdays`/`weekly:DAY` first; optional cron expressions later (check whether `croniter` is already in `requirements.txt` before adding). | WI-3.1, WI-3.5 |
| M5 | **Tasks and directives created from chat through tools**, with the tools calling back into the app. | [source] `mitra/letta_tools/task_tools.py` (README for the rest) | Ours: deterministic parser first, LLM extraction with confirmation, no agent-side tool sandbox. | WI-3.2, WI-3.3 |
| M6 | **MCP as a single meta-tool** `use_mcp_tool(server_name, tool_name, arguments-as-JSON-string)`. `McpManager` keeps one `ClientSession` per enabled server loaded from the database, supports stdio, streamable-HTTP and SSE transports, and offers connect, disconnect, reconnect, `call_tool`, `list_all_tools`. The bridge is Letta-specific: the tool posts to an internal HTTP endpoint with an `X-Internal-Token` header. | [source] `mitra/services/mcp_manager.py`, `mitra/letta_tools/mcp_bridge_tool.py` @eb870e3 | Idea only (Mitra has no license). Phase 5: one internal registry entry, every call through the Consent Gate; no Letta bridge or internal HTTP hop needed. | WI-5.1 |

## 3. Weaknesses in the references we deliberately avoid [source]

Mitra scheduler/heartbeat:
- No claim or lock on due tasks and unbounded `asyncio.create_task` per due task → a slow
  tick or a second process can execute a task twice. **Ours:** conditional claim on
  `next_check_at`, bounded work per tick.
- Scheduled tasks are prompts to the LLM ("execute this task now"), so a reminder needs a
  model call and can fail or ramble. **Ours:** reminders are deterministic messages.
- A failed task is marked `failed` and never retried; no notification caps, quiet hours or
  attempt limits; naive UTC datetimes. **Ours:** attempt caps, quiet hours, digest,
  timezone-aware storage.
- The heartbeat lets the model act freely and only logs afterwards. **Ours:** typed
  actions through an executor with autonomy levels (ADR 0002).

Syne:
- README and code disagree (write-time update versus append-only). **Ours:** the spec
  follows the code and cites the source.
- Gate fails open on internal errors; unknown memory sources rank below everything;
  default cap differs between README (1000) and code (50). **Ours:** fail closed for
  `high` actions, explicit source ranks, one documented default.
- Very large single modules (`agent.py`, `conversation.py`, `communication/telegram.py`).
  **Ours:** thin handlers, one service per concern.

## 4. Not adopted (and why)

Letta memory server (external dependency; own memory suffices), shell/file-write tools
and the shell guard (different risk profile for a private bot), self-modifying abilities,
remote WebSocket nodes, WhatsApp bridge, Linux-style octal permission tiers (single owner;
we use per-action risk classes), OAuth reuse of consumer subscriptions, client approval
flow of Mitra (single owner), LLM-editable global config.

## 5. Copy log

No code or prompt text has been copied yet. If that changes, add a row here:
source file, commit hash of the reference, target file, modifications, `NOTICE` entry added.

| Date | Source (repo/file@commit) | Target | Modifications | NOTICE added |
|---|---|---|---|---|
| — | — | — | — | — |

**Decision (WI-0.4, 2026-09-26):** HelloMate is MIT-licensed and Syne is Apache-2.0, so copying
Syne code would need a `NOTICE` entry and file headers. We copy **nothing**: all borrowed items are
reimplemented from the algorithm, and Mitra (no license) is ideas only. No `NOTICE` file is
created. If this changes, add a row above and create `NOTICE` in the same PR.
