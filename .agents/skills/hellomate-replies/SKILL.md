---
name: hellomate-replies
description: Change HelloMate reply prompts, context assembly, sanitizing, owner learning, provider settings, or contact routing while preserving private drafts and running the offline Eval Lab gate. Use for changes that affect generated replies or their delivery.
---

# HelloMate replies and evaluation

Read `AGENTS.md` and `docs/EVAL_LAB_AGENT_RUNBOOK.md` from the repository root.
Before changing reply-affecting code, run the required offline baseline:

```bash
.venv/bin/python scripts/run_eval.py \
  --dataset evals/datasets/regression.jsonl \
  --provider fixture \
  --output-json /tmp/hellomate-eval.json \
  --output-report /tmp/hellomate-eval.md
```

Inspect the report and exit status. A failure blocks the change: report the hard
failures without weakening cases or thresholds. After the change, rerun this gate
and the relevant behavior tests. Fixture success validates the evaluator and
synthetic cases; it is not evidence of live model quality.

## Trace the affected path

- Delivery: contact handlers → debounce/shared `incoming.py` → `ReplyService`
  → `SuggestionsService`. Ordinary direct contact chats also use draft policy;
  `/assistant` is a separate owner-only flow with isolated memory.
- Generation: `reply_service.py`, `prompt_registry.py`, `context_compiler.py`,
  `app/models/context.py` and the `llm/` facade/providers. Check required policy
  blocks, optional context budget, provenance and sanitizing together.
- Learning: real owner messages → owner pairing/style services; proposals and
  curated examples have their own acceptance rules. Do not turn generated drafts
  into genuine owner messages or auto-accept learning proposals.
- Experiments: candidate evaluation, shadow review, model decision and fine-tuning
  gate services. Reports and recommendations must not silently change production
  configuration or start training.

Only load the services relevant to the task; use `docs/agents/project-map.md`
for their regression tests. For shared constructor/config changes, inspect both
`app/main.py` and `app/api/main.py` composition paths.

## Preserve the boundaries

Contact modes are `suggest` and `off`; legacy `auto` becomes a draft. A shadow
`auto` recommendation is not permission to send. Test Business text/voice and
ordinary direct-chat behavior when delivery changes. Scheduled greetings must
continue respecting contact policy. Preserve contact-keyed memory and distinguish
`authored_by="owner"` from generated content.

Required prompt policy must survive context truncation. Keep private data out of
public fixtures and generation metadata. Primary, fallback and experimental
providers can have different destinations; do not switch one implicitly. Embedding
model changes require rebuilding affected recall/RAG vectors.

Live comparisons consume configured model capacity and may process private data.
Run them only when requested or explicitly authorized; use the runbook and keep
owner-approved data and reports out of Git. Report provider/model, dataset,
configuration and observed failures for an authorized comparison; fixture metrics
must never be presented as live inference results.
