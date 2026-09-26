# 0005. Assistant memory lives in its own table, `assistant_memories`

Status: accepted (2026-09-27). The owner answered the three open questions: memory is shared by all
assistant profiles; automatic capture is ON from the start; and the assistant should decide by itself
what to remember (manual "remember ..." and `/remember` are only the way to force something in).

## Context

The gap table (BASELINE H) shows that the assistant has one memory only: a 20-message window under a
negative key. Everything richer is contact-only: facts (`contact_facts`), summaries, message recall and
notes (`documents`, written by `/remember`, read only by the contact pipeline). The assistant needs
durable facts about the owner ("my daughter is Varya", "I prefer short answers"), with the rules borrowed
in BORROWED_SOLUTIONS S1-S7 (write-time filter, append-only writes, dedup, recall-time conflicts,
permanent vs transient, decay).

## Options

**A. Reuse `documents` / `rag_service`.** Exists and embeds chunks. But it stores free-text notes cut into
500-character chunks, with no category, permanence, source, recall count or superseded marker; it is
keyed only by the caller's id (no scope, no profile); retrieval scores every chunk in pure Python. The
borrowed rules cannot be expressed without rewriting most of it, and it would blur "notes for contacts"
and "memories of the owner".

**B. A new table `assistant_memories` (chosen).** One atomic fact per row with the fields the rules need,
keyed by `owner_id`, separate from every contact table by construction.

**C. Reuse `contact_facts` with an owner key.** One value per fixed key per contact; wrong shape for
open-ended facts; its extraction and prompts are contact-specific.

## Decision

Create `assistant_memories` in WI-1.3:

- `id`, `owner_id` (BigInteger), `profile_id` (nullable: null = shared by all profiles of the owner),
  `content` (short text), `category` (nullable), `permanence` (`permanent` | `transient`),
  `source` (`user_confirmed` | `observed` | `auto_captured` | `system`), `recall_count`,
  `created_at`, `updated_at`, `last_recalled_at` (UTC text, the format of `utc_iso`),
  `retired_at` (nullable; an explicit owner edit retires a row, nothing is overwritten),
  `embedding` (float32 blob), `embedding_model`, `embedding_dim`.
- Indexes `(owner_id, retired_at)` and `(owner_id, category)`.
- Rules exactly as BORROWED S1-S7: append-only writes; dedup at similarity 0.85 inside a category;
  conflicts resolved at recall time by source priority then recency, returned with `authoritative` /
  `conflicted` flags; recall boost `log2(recall_count + 1) * 0.02`; transient rows capped (default 500)
  and evicted lowest `recall_count` then oldest, decay computed lazily (Decay v3).
- `profile_id` stays null for normal memories (shared by every profile of the owner). Column kept for a
  profile-private memory later.
- **The assistant decides what to remember.** Automatic capture is **on by default** (setting
  `assistant_memory_capture_enabled`, owner can switch it off). Only the owner's own messages in the
  assistant chat are considered; assistant replies and anything from contacts are never stored. Every
  candidate passes the three-layer filter: rules, a local-model evaluator (JSON, strict parse, any
  doubt = skip) and similarity dedup. Because capture is on, the safeguards are part of the same
  work item: (1) the owner sees what was stored (a short "🧠 Запомнил: ..." note with a [Забыть]
  button, switch `assistant_memory_notify`); (2) `/memory` lists, and `/memory forget <id>` removes;
  (3) a memory suite in the assistant eval set (WI-1.6 runner) must pass before the filter ships.
- An explicit "remember ..." in the assistant chat, and `/remember` while an assistant profile is active,
  write `permanent` / `user_confirmed`: the strongest source, never evicted by decay. Outside an
  active assistant chat `/remember` keeps writing `documents`, unchanged. Old notes are not migrated.
- Every vector row stores `embedding_model` and `embedding_dim`. WI-2.2 uses them to find stale vectors
  and also adds `embedding_model` to `conversation_message_embeddings` and `document_chunks`, because
  today a model change makes recall silently empty (different size) or meaningless (same size).
- Retrieval: score in `asyncio.to_thread` (a few hundred rows); switch to the vectorized search of
  WI-2.6 when an owner's memory grows.
- Privacy: assistant memory is never returned by a contact endpoint or prompt; export and full delete
  (WI-3.10) cover it; the text is sent to the configured embedding model (local by default).

## Consequences

- One more table and service, and two "note" stores with different meanings; the help text must say so.
- Automatic capture on by default means wrong or sensitive memories are possible; the visible note, the
  forget button, `/memory` and the eval gate are the mitigation, and the owner can switch capture off.
- The gap items H2 (filter, dedup, permanence, source priority) all land in one place (WI-1.3).
- Isolation is structural for memory from day one; the older negative-key history gets its own step (WI-1.7).
- The three questions are closed (owner, 2026-09-27); profile-private memory remains possible later.
