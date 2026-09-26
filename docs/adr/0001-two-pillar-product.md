# 0001. Two-pillar product: contact companion and personal assistant

Status: accepted (2026-09-26)

## Context

HelloMate started as a Telegram Business companion: it drafts replies to the owner's
contacts, learns each contact and the owner's voice, and exposes an admin Mini App.
The owner-only `/assistant` mode (profile personas with isolated history) was a side
feature. The owner now wants to develop HelloMate as a **personal assistant** as well,
including task follow-up and, later, autonomy and tools.

Two reference projects were reviewed for ideas (not code): Syne (memory quality,
consent gate) and Mitra (directives, scheduled tasks, heartbeat).

## Decision

HelloMate has two pillars with a shared platform:

1. **Contact companion** — private drafts for contact chats. Unchanged.
2. **Personal assistant** — owner-only assistant with its own memory, tasks,
   directives, follow-up loop and, later, tools.

Shared platform: LLM provider layer, sync SQLAlchemy storage, i18n, Mini App,
background execution, Eval Lab.

Invariants that hold for both pillars:

- Contact replies remain drafts in the Suggest Inbox. No automatic sending to contacts.
- Contact memory stays keyed by the contact's `user_id`.
- Assistant memory is profile-scoped and never merged into contact memory.
- The assistant reaches contact data only through explicit, owner-initiated, logged
  tools, or through derived signals (for example "chat unanswered for 3 days"), never
  raw contact messages, and never toward a non-local provider without opt-in.
- Everything proactive is addressed to the owner only.
- Learning proposals and model promotion need explicit owner approval.

Not adopted from the references: Letta, shell/file-write tools, self-modifying
abilities, remote nodes, WhatsApp bridge, LLM-editable global config.

## Consequences

- `AGENTS.md`, `CONTEXT.md` and the project map describe both pillars.
- Assistant work has its own module set and tests; changes that touch contact reply
  context still pass the Eval Lab gate.
- Scope discipline: assistant features must not weaken contact privacy defaults.
