# Personal assistant backlog

Single place to control plan execution. Scope and acceptance criteria live in
[IMPLEMENTATION_SPEC.md](IMPLEMENTATION_SPEC.md); borrowed designs in
[BORROWED_SOLUTIONS.md](BORROWED_SOLUTIONS.md).

## Working rules (mandatory for agents)

1. **Read first.** At the start of a task read this file and query agentmemory
   (`memory_recall` / `memory_smart_search` and `memory_lesson_recall`, project `hellomate`).
2. **Update on every state change.** Move the item's `Status`, set `Updated`, add a short
   note (PR/commit, test result, blocker). One item `in-progress` per agent at a time.
3. **Write to agentmemory** whenever something is decided, finished or discovered, and when
   a backlog item changes state (`memory_save`, project `hellomate`; reusable lessons via
   `memory_lesson_save`). Do not store secrets, real infrastructure details or owner ids in
   this repository; those stay in private memory.
4. An item is `done` only when its acceptance criteria and the common definition of done
   in the spec are met and verified (tests run, results reported).
5. Adding or splitting items is allowed; keep IDs stable. Mirror to a GitHub issue when the
   item is accepted (`Issue` column).

Statuses: `todo` · `in-progress` · `blocked` · `done` · `dropped`.

## Milestones

- **M0 — Documentation and baseline:** P0 items.
- **M1 — Local assistant with task follow-up (trimmed after review):** WI-0.1 (short), WI-0.2,
  WI-1.1, WI-3.1 … WI-3.5, WI-3.9 (voice), WI-3.11 (pause/backoff). No autonomy levels,
  no risk classes, no memory yet.
- **M2 — Memory and observability:** WI-1.2 … WI-1.4, WI-2.x, WI-3.6, WI-3.7.
- **M3 — Tools and extensions:** Phases 4–5.

## Items

| ID | Title | Phase | Status | Depends | Issue | Updated | Notes |
|---|---|---|---|---|---|---|---|
| DOC-1 | ADRs 0001–0003, ARCHITECTURE, IMPLEMENTATION_SPEC, PLAN | P0 | done | — | — | 2026-09-26 | Uncommitted at time of writing |
| DOC-2 | BORROWED_SOLUTIONS, BACKLOG, agent rules in AGENTS.md | P0 | done | DOC-1 | — | 2026-09-26 | Syne is Apache-2.0; Mitra has no license |
| DOC-3 | Apply plan-review fixes to docs (timezone, multi-owner, owner-level tasks, delivery, M1 scope) | P0 | done | DOC-2 | — | 2026-09-26 | Review findings in agentmemory |
| WI-0.1 | Gap table + ADR 0004 (memory storage choice) | P0 | todo | — | — | 2026-09-26 | Writes `BASELINE.md`; must also cover greetings, mood, `/remember` (rag notes), weather, and structural isolation of assistant rows |
| WI-0.2 | OpenRouter/OpenAI-compatible URL check | P0 | todo | — | — | 2026-09-26 | |
| WI-0.3 | Baseline test + Eval Lab run | P0 | todo | — | — | 2026-09-26 | |
| WI-0.4 | Attribution decision (NOTICE file, repo license check) | P0 | todo | — | — | 2026-09-26 | Needed only if Syne code is copied |
| WI-0.5 | Verify README-only borrowed items (S9–S12, M6) in source | P0 | todo | — | — | 2026-09-26 | history tools, cmd_repair/memory, shell_guard, fetch_url, loop_detection, mcp_manager |
| WI-1.1 | Per-pillar provider settings (+ anthropic provider) | P1 | todo | WI-0.2 | — | 2026-09-26 | ADR 0003 |
| WI-1.2 | Assistant context compiler | P1 | todo | — | — | 2026-09-26 | |
| WI-1.3 | Assistant memory (append-only, recall-time conflicts, decay v3) | P1 | todo | WI-0.1 | — | 2026-09-26 | Updated per BORROWED S1–S7 |
| WI-1.4 | Assistant history search/expand | P1 | todo | WI-0.5 | — | 2026-09-26 | |
| WI-1.5 | Contact fact dedup/conflict (Eval-gated) | P1 | todo | WI-0.1, WI-0.3 | — | 2026-09-26 | Only if gap confirmed |
| WI-2.1 | `/status` and `/repair` | P2 | todo | WI-1.1 | — | 2026-09-26 | |
| WI-2.2 | Resumable re-embed job | P2 | todo | WI-0.5 | — | 2026-09-26 | |
| WI-3.1 | Task storage and service | P3 | todo | — | — | 2026-09-26 | Migration from head `99aabbccdde0` |
| WI-3.2 | `/task` commands, buttons, time parser | P3 | todo | WI-3.1 | — | 2026-09-26 | |
| WI-3.3 | Natural-language capture with confirmation | P3 | todo | WI-3.2, WI-1.1 | — | 2026-09-26 | |
| WI-3.4 | Action model, executor, action log | P3 | todo | WI-3.1 | — | 2026-09-26 | |
| WI-3.5 | Heartbeat tick (RuleDecider) | P3 | todo | WI-3.4 | — | 2026-09-26 | Runs in bot JobQueue |
| WI-3.6 | Mini App: Tasks and Activity | P3 | todo | WI-3.4 | — | 2026-09-26 | |
| WI-3.7 | Directives (with goal priority) | P3 | todo | WI-1.2 | — | 2026-09-26 | |
| WI-3.8 | Commitment proposals from owner-authored messages + derived signals (off by default) | P3 | todo | WI-3.5 | — | 2026-09-26 | Bridge between pillars; contact text never creates tasks directly |
| WI-3.9 | Voice input for the assistant (dictate tasks) | P3 | todo | WI-3.2 | — | 2026-09-26 | `voice.py` has no assistant routing today; moved up from Phase 5 |
| WI-3.10 | Export, full delete and retention of assistant data | P3 | todo | WI-3.4 | — | 2026-09-26 | Action-log pruning included |
| WI-3.11 | Backoff on ignored notifications, auto-pause, `/pause` `/resume` | P3 | todo | WI-3.5 | — | 2026-09-26 | Part of M1 |
| WI-3.12 | Task run history (recurring series, statistics) | P3 | todo | WI-3.1 | — | 2026-09-26 | `assistant_task_runs` |
| WI-3.13 | Unify greetings, mood and notes with the assistant | P3 | todo | WI-0.1 | — | 2026-09-26 | Scope decided by the WI-0.1 gap table |
| WI-1.6 | Assistant eval sets (task parsing ru/en, memory filter) | P1 | todo | WI-0.3 | — | 2026-09-26 | Synthetic, offline, alongside Eval Lab |
| WI-2.3 | Per-pillar cloud budget guard and usage view | P2 | todo | WI-1.1 | — | 2026-09-26 | Uses `generation_runs` token counts |
| WI-2.4 | Local-model priority for contact drafts over assistant calls | P2 | todo | WI-1.1 | — | 2026-09-26 | Shared Ollama contention |
| WI-4.1 | Tool registry | P4 | todo | WI-3.4 | — | 2026-09-26 | Spec after M1 use |
| WI-4.2 | Consent Gate | P4 | todo | WI-4.1 | — | 2026-09-26 | BORROWED S8 |
| WI-4.3 | Read-only tools (search, fetch, notes) | P4 | todo | WI-4.2 | — | 2026-09-26 | |
| WI-5.1 | MCP bridge | P5 | todo | WI-4.2 | — | 2026-09-26 | |
| WI-5.2 | Autonomy levels 1–2 (LLM Decider) | P5 | todo | WI-3.5, WI-4.2 | — | 2026-09-26 | Offline eval from action log first |

## Change log

- 2026-09-26: backlog created; DOC-1, DOC-2 completed.
- 2026-09-26: plan review applied (DOC-3): docs corrected; M1 trimmed; added WI-1.6, WI-2.3,
  WI-2.4, WI-3.9 … WI-3.13; WI-3.8 redefined as commitment proposals; voice moved from P5 to P3.
