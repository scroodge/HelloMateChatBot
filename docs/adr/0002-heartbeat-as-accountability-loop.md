# 0002. Heartbeat is a deterministic-first accountability loop with a decision seam

Status: accepted (2026-09-26)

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
   cap, per-task attempt cap, storm protection after downtime (collapse into a digest).

## Consequences

- Ticks cost no tokens by default and behave predictably on local models.
- Moving to LLM-assisted deciding means adding a `Decider` implementation and enabling
  level 1; executor, log and UI stay unchanged.
- Every decision is recorded (context digest, chosen actions, rationale), which later
  supplies data to evaluate an LLM decider offline before it may act.
- The tick must be idempotent: the database is the source of truth and a claim on
  `next_check_at` prevents duplicate notifications when ticks overlap or restart.
