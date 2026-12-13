# Personal assistant: documentation index

Current direction (2026-12-12). Maintain the existing owner assistant, tasks and
reminders. General tools, MCP and additional autonomy are deferred. See the
[contact plan](../CONTACT_PLAN.md) for active development and the
[backlog](BACKLOG.md) for status. Earlier design notes describe the original scope.

## Reading order

| Document | Purpose |
|---|---|
| [../adr/0001-two-pillar-product.md](../adr/0001-two-pillar-product.md) | Two pillars and the invariants that never change |
| [../adr/0002-heartbeat-as-accountability-loop.md](../adr/0002-heartbeat-as-accountability-loop.md) | Heartbeat design, at-least-once delivery, backoff, decision seam |
| [../adr/0003-per-pillar-llm-providers.md](../adr/0003-per-pillar-llm-providers.md) | Separate provider settings for assistant and contacts |
| [../adr/0004-date-parsing.md](../adr/0004-date-parsing.md) | Own grammar first, `dateparser` as guarded fallback |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Topology, modules, data model, task state machine (5.2), privacy, tests |
| [DATE_CASES.md](DATE_CASES.md) | Date-parsing rules R1–R10 and the reference test cases |
| [IMPLEMENTATION_SPEC.md](IMPLEMENTATION_SPEC.md) | Work items with acceptance criteria (authoritative for scope) |
| [BACKLOG.md](BACKLOG.md) | Status of every work item; mandatory working rules |
| [BORROWED_SOLUTIONS.md](BORROWED_SOLUTIONS.md) | What was taken from Syne (Apache-2.0) and Mitra (ideas only) |

[BASELINE.md](BASELINE.md) (facts, baseline runs, memory gap table) and
[ADR 0005](../adr/0005-assistant-memory-storage.md) (assistant memory storage, proposed) are written.

## Owner decisions (2026-09-26)

1. Test on a local model; keep API options (ChatGPT/OpenAI, Claude, OpenRouter). Contacts
   stay local by default; settings are separate per pillar.
2. First capability: reminders and tasks for the day; more tools later.
3. Heartbeat is wanted to control task completion; deterministic-first, LLM optional.
4. The project stays a contact companion **and** becomes a personal assistant.
5. Every work item is tracked in the backlog; agents read and write agentmemory.

## Review amendments (self-review against code and the September 2026 market)

- Fixed: timezone source, multi-admin, owner-level tasks (no active profile needed), voice
  in Phase 3, structural isolation of assistant rows.
- Reliability: at-least-once delivery, backoff on ignored notifications, auto-pause, `/pause`.
- M1 trimmed to tasks, follow-up and pause (voice deferred); memory, autonomy levels and risk classes
  come later.
- Market signal: reminders and memory are commodity; OpenAI replaced the model-inferred
  Pulse with explicit scheduled tasks (June 2026). The unique value is the bridge to the
  contact pillar (commitment proposals from the owner's own messages, nudge drafts in the
  Suggest Inbox) with draft-only trust and measured quality.

## Path to autonomy (deferred)

Later autonomy is an extension of the same pipeline: `collect → decide → execute → log`,
a `Decider` interface (rules first, LLM proposer later), typed actions through one executor,
autonomy levels 0/1/2 and risk classes (introduced in Phase 4 with the Consent Gate), a
decision log usable as offline evaluation data, typed context compilation and contact data
only as derived signals or approved proposals.
