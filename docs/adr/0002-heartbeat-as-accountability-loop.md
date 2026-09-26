# 0002. Heartbeat is a deterministic-first accountability loop with a decision seam

Status: accepted (2026-09-26); amended 2026-09-26 after plan review (delivery semantics,
backoff and pause, reduced M1 scope)

## Context

The owner wants the assistant to **control task completion**: notice open or overdue
tasks and follow up. Mitra's heartbeat (LLM wakes on a timer and thinks) was the
inspiration, but a model-driven loop is costly, noisy on small local models, and unsafe
without action logging and confirmation. The owner also wants the option to grow toward
autonomous thinking later.

## Decision

1. The heartbeat is a periodic **tick** (default every 60 s) running in the Telegram
   bot's `JobQueue` (same event loop as the bot; see ARCHITECTURE "Runtime topology").
2. Each tick is a pipeline: `collect context → decide → execute → log`.
3. `decide` is behind an interface (`Decider.decide(ctx) -> Decision`). Version 1 is a
   pure **rule-based** decider (due/overdue/snooze/attempts/quiet hours). It calls no LLM.
   An LLM may be used only to word a notification or produce an optional daily summary.
4. Decisions are lists of **typed Actions** (`NotifyOwner`, `CreateTask`, `UpdateTask`,
   `NoOp`, later tool calls). All actions go through one `ActionExecutor` that enforces
   autonomy level, quiet hours, caps and writes the action log with a rationale.
5. Autonomy level is a setting: `0` rules only (default), `1` LLM proposes and the owner
   confirms with a button, `2` LLM may execute low-risk action types on its own.
   Levels 1–2 are not built in the first release; the setting and seam exist.
6. Guardrails apply at every level: owner-only recipient, quiet hours, daily notification
   cap, per-task attempt cap, storm protection after downtime (collapse into a digest),
   backoff when notifications are ignored, automatic pause after repeated ignores and a
   manual `/pause` (market evidence: ChatGPT retired the model-inferred Pulse in favor of
   explicit, user-defined scheduled tasks that pause when the user is inactive).
7. Delivery is **at-least-once**: a lease is taken before sending, attempts are counted
   only after a confirmed send, and a failed send is retried with backoff. A rare duplicate
   is acceptable; a silently lost reminder is not.
8. First release scope: typed actions, one executor and the log exist; autonomy levels and
   risk classes are introduced with the Consent Gate in Phase 4, when they have a use.

## Consequences

- Ticks cost no tokens by default and behave predictably on local models.
- Moving to LLM-assisted deciding means adding a `Decider` implementation and enabling
  level 1; executor, log and UI stay unchanged.
- Every decision is recorded (context digest, chosen actions, rationale), which later
  supplies data to evaluate an LLM decider offline before it may act.
- The database is the source of truth. A short lease on `next_check_at` prevents parallel
  ticks or a second bot instance from sending simultaneously; confirmation of the send, not
  the lease, advances the follow-up state (see ARCHITECTURE 5.2).
- Ticks are per owner (several admins are possible) and never require an active assistant
  profile.
