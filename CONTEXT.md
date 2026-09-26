# HelloMate

HelloMate is a private, owner-controlled assistant with two pillars: a **contact companion** that drafts replies in the owner's voice, and a **personal assistant** that helps the owner directly (memory, tasks, follow-up). Its language distinguishes the owner's stable voice from relationship-specific adaptation, and assistant concepts from contact concepts. See `docs/adr/0001-two-pillar-product.md`.

## Language

**Core voice**:
The owner's stable writing manner across conversations, including characteristic tone, phrasing, and reply habits. It is learned only from owner-approved examples.
_Avoid_: Global persona, universal style

**Relationship layer**:
The owner-seeded, per-contact adaptation of the core voice for a particular relationship, such as degree of warmth, formality, teasing, and disclosure. Refinements are suggestions until the owner approves them.
_Avoid_: Per-friend persona, contact voice

**Approved style example**:
A genuine owner-approved message–reply pair that represents the core voice and is eligible to shape future drafts.
_Avoid_: Training message, raw chat sample

**Immediate style learning**:
The use of approved style examples as retrieved context in subsequent drafts, without changing model weights.
_Avoid_: Live fine-tuning, continuous training

**Fine-tuning run**:
An owner-triggered batch update of model weights using approved style examples, permitted only after an evaluation shows improvement over the current draft strategy.
_Avoid_: Scheduled training, automatic retraining

### Personal assistant (planned; see `docs/assistant/`)

**Assistant profile**:
A named owner-only persona with its own isolated conversation, memory, directives and tasks. Implemented as `assistant_profiles`; the rest is planned.
_Avoid_: Bot personality, contact persona

**Assistant memory**:
Facts the assistant keeps about the owner, scoped to a profile. Explicit facts are permanent; auto-captured ones are transient and can decay. Never merged with contact memory.
_Avoid_: Contact facts, global memory

**Directive**:
An owner-authored instruction to the assistant of kind persona, purpose, goal or standing instruction.
_Avoid_: Prompt hack, system rule

**Task**:
An owner item with an optional due time, status (open, done, snoozed, dropped), optional recurrence, and a follow-up policy.
_Avoid_: Reminder-only, todo list

**Heartbeat**:
The periodic tick that checks tasks and follows up with the owner. Deterministic-first: rules decide, no model call by default. Addressed to the owner only.
_Avoid_: Autonomous thinking, background agent

**Action**:
A typed thing the assistant does (notify the owner, create or update a task, later a tool call), executed through one executor that applies limits and logs it.
_Avoid_: Side effect, tool call (a tool call is one kind of action)

**Autonomy level**:
How much the assistant may do without asking: 0 rules only, 1 proposes and the owner confirms, 2 acts on low-risk actions. Default is 0.
_Avoid_: Agent mode

**Consent**:
The owner's explicit per-action approval (Yes/No button) required for high-risk actions and for tainted turns. Planned with tools.
_Avoid_: Permission prompt

**Contact-derived signal**:
An aggregate fact about a contact (for example days since last reply) offered to the assistant instead of message text. Off by default.
_Avoid_: Contact data access

**Commitment proposal**:
A suggested task extracted from the owner's own messages in a contact chat (for example "I'll send it tomorrow"). It becomes a task only after the owner approves; contact-authored text never creates tasks.
_Avoid_: Auto-created task, contact request
