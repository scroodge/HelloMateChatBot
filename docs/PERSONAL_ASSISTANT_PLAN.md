# HelloMate as a two-pillar product: contact companion + personal assistant

Status: proposal, 2026-09-26. Not implemented. Sources: README/structure review of
`riyogarta/syne` and `bipulluitel/mitra-ai-assistant` (ideas only; no code is copied
— Mitra has no license, Syne's is "Other"). Their source code was not audited.

Tracking: [assistant/BACKLOG.md](assistant/BACKLOG.md). Borrowed designs with evidence and
licensing: [assistant/BORROWED_SOLUTIONS.md](assistant/BORROWED_SOLUTIONS.md). Correction to
the header note: Syne is Apache-2.0 (code reuse allowed with attribution); Mitra has no
license (ideas only). Syne's write-time "update on 0.70–0.84 similarity" from its README
is not what its code does; the spec follows the code.

Documents: ADRs [0001](adr/0001-two-pillar-product.md),
[0002](adr/0002-heartbeat-as-accountability-loop.md),
[0003](adr/0003-per-pillar-llm-providers.md); design
[assistant/ARCHITECTURE.md](assistant/ARCHITECTURE.md); work items
[assistant/IMPLEMENTATION_SPEC.md](assistant/IMPLEMENTATION_SPEC.md). This file is the
overview; the spec is authoritative for scope and acceptance criteria.

## Review amendments (2026-09-26)

A self-review against the code and the September 2026 market changed the plan:

- Doc errors fixed: timezone via `ProfileService.effective_timezone`; several admins are
  possible (per-owner heartbeat); tasks are owner-level and need no active profile; voice
  input moved into Phase 3; structural isolation of assistant rows.
- Reliability: at-least-once delivery, backoff on ignored notifications, auto-pause and
  `/pause`. Market signal: OpenAI retired the model-inferred Pulse in June 2026 for explicit
  scheduled tasks, which supports the deterministic, user-defined design.
- M1 trimmed: tasks, follow-up, voice, pause; no memory, autonomy levels or risk classes yet.
- Added: assistant eval sets, cloud budget guard, local-model priority, export/wipe/retention,
  task run history, unification with greetings/mood/notes.
- Differentiation: reminders and memory are commodity in 2026; the unique value is the
  bridge to the contact pillar (commitment proposals from the owner's own messages, nudge
  drafts in the Suggest Inbox), with draft-only trust and measured quality.

## Path to autonomy

Autonomous thinking is a later extension of the same pipeline, not a rewrite. Seams built
in the first release: (1) tick pipeline `collect → decide → execute → log`; (2) a
`Decider` interface, rules first, LLM proposer later; (3) typed Actions through a single
executor; (4) autonomy level setting 0/1/2, default 0; (5) a decision log with rationale
that later serves as offline evaluation data; (6) typed context compilation; (7) contact
data only as derived signals. Path: rules → LLM proposes, owner confirms → low-risk
actions on its own → multi-step reasoning with tools behind the Consent Gate.

## Product decision

HelloMate keeps its first pillar (private drafts for the owner's contact chats) and
grows a second: a full **personal assistant** for the owner (`/assistant` and beyond).

Invariants that do NOT change:

- Contact replies stay private drafts in the Suggest Inbox; no automatic sends to contacts.
- Contact memory stays keyed by the contact's `user_id`.
- Assistant memory is profile-scoped and isolated from contact memory. The assistant
  may only read contact data through explicit, owner-initiated, audited tools.
- Learning proposals and model promotion need explicit owner approval.
- Anything proactive is addressed to the **owner only**.

Required doc follow-ups: extend `AGENTS.md` and `CONTEXT.md` (assistant vocabulary:
Directive, Reminder, Heartbeat, Tool, Consent), add an ADR for "two pillars".

## Borrowed ideas (reimplemented)

| Source | Idea | Lands in |
|---|---|---|
| Syne | Write-time memory filter (rules → local LLM → similarity dedup) | Phase 1 |
| Syne | Conflict resolution by similarity thresholds + source priority | Phase 1 |
| Syne | Permanent vs decaying memories | Phase 1 |
| Syne | Lean history window + semantic history search/expand | Phase 1 |
| Syne | Consent Gate with taint tracking, tool permission tiers | Phase 4 |
| Syne | Resumable re-embed command, status/repair diagnostics | Phase 2 |
| Mitra | Directives (persona/purpose/goal/standing instruction) | Phase 3 |
| Mitra | Scheduled tasks created from chat | Phase 3 |
| Mitra | Heartbeat with context, activity log | Phase 3 |
| Mitra | MCP bridge | Phase 5 |

Rejected: Letta, shell/file-write tools, self-modifying abilities, remote nodes,
WhatsApp bridge, LLM-editable global config.

## Phases

### Phase 0 — Baseline (1–2 days)
Read `memory_service`, `contact_facts_service`, `summary_service`, `recall_service`,
`assistant_service`, `background_worker`. Produce an exists / partial / missing table
for every borrowed idea. Run Eval Lab for a baseline. Write the ADR and doc updates.

### Phase 1 — Assistant foundation (first priority)
- Assistant memory: explicit "remember" facts (permanent) vs auto-captured (decaying,
  capped), with write-time filter and conflict resolution. Local LLM for filtering.
- Assistant history search/expand tools over its own archive.
- Assistant context compiler: typed context (profile persona, directives, memory,
  recent window) reusing `context_compiler` patterns; prompt versions in `prompt_registry`.
- Contact-side memory quality (same dedup/conflict logic in `contact_facts_service`),
  gated by Eval Lab.
- Separate provider settings for the assistant and for contacts (today the provider is
  global); add an Anthropic provider if direct Claude API is wanted.

### Phase 2 — Ops and observability
- `/status` and `/repair` owner diagnostics (DB, provider, embeddings, worker queue).
- Resumable re-embed job on the durable queue.
- Mini App "Activity" tab: jobs, reminders, heartbeat runs, tool calls.

### Phase 3 — Assistant autonomy (owner-only)
- Directives table + Mini App editor; injected into assistant context.
- Tasks and reminders from chat ("remind me to call X today"), executed by
  `background_worker`. A task has a due time, a status (open / done / snoozed /
  dropped) and a follow-up policy.
- Heartbeat = **accountability loop**, not autonomous thinking. Each tick is mostly
  deterministic: select open tasks that are due or overdue, apply the follow-up policy
  (re-ask after N minutes, escalate wording, stop after M attempts), and send the owner
  a notification with Done / Snooze / Drop buttons. The LLM is optional and only used
  for wording or a daily summary, so ticks cost no tokens by default.
- Guardrails: quiet hours, daily notification cap, per-task attempt cap, owner-only
  recipient. Every tick and its outcome is written to the Activity log.
- Later, optional: heartbeat inputs from contacts (unanswered chats, birthdays) as
  derived signals only, never raw contact messages.

### Phase 4 — Tools with consent
- Tool registry with permission per tool and owner Consent Gate (inline Yes/No),
  re-armed when a turn is tainted (attachment, URL, external fetch).
- First tools, read-only: web search, URL fetch (SSRF-hardened), notes, calendar-like
  reminders. Each call logged to the Activity tab.

### Phase 5 — Extensibility
- MCP client bridge, allowlisted per server, every call through Consent Gate.
- Voice/document input for the assistant reusing existing voice handler.

## Risks
- Scope creep dilutes the contact pillar: keep Eval Lab gate and separate test suites.
- Privacy: assistant tools must not become a side door into contact data.
- Provider: assistant may use a stronger remote model, but contact data defaults to local.
  Provider settings must stay separate per pillar.
- Sync SQLAlchemy and two event loops (bot vs API): heartbeat/scheduler must run through
  `background_worker`, not loop-bound clients shared across threads.
- Every schema change needs an Alembic revision plus an upgrade test.

## Decisions taken
1. Providers: test on local models first; keep API options (ChatGPT/OpenAI, Claude,
   OpenRouter). OpenRouter and other OpenAI-compatible services work via
   `LLM_PROVIDER=openai` + `LLM_BASE_URL`; Claude needs its own provider (or OpenRouter).
   Provider settings become **separate per pillar** (assistant vs contacts); contacts
   default to local. Add to Phase 1.
2. First tool: tasks/reminders for the day; further tools decided later.
3. Heartbeat is in scope as task-completion control (Phase 3), deterministic-first.

## Open decisions
1. Follow-up defaults: interval, max attempts, quiet hours.
2. Should a missed task carry over to the next day automatically?
