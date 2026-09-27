# HelloMate Eval Lab

Phase 19 makes prompt, context, and provider changes measurable before they reach production.

`datasets/regression.jsonl` is checked in and contains synthetic cases only. It follows the provider-neutral schema in `docs/PHASE_18_24_PLAN.md`; `fixture_reply` is a deliberately checked-in synthetic response used only by the offline CI provider. `expected_properties` supports `max_length:N`, `contains:text`, and `requires_clarification`; `forbidden_properties` supports `forbid:text`.

Owner-approved cases belong in `evals/owner_approved/`, which is ignored by Git. Keep a contact exclusively in either development/regression or holdout data; never move a real contact into a checked-in fixture.

Run the deterministic synthetic gate (the same command CI runs):

```bash
python scripts/run_eval.py \
  --dataset evals/datasets/regression.jsonl \
  --provider fixture \
  --output-json /tmp/hellomate-eval.json \
  --output-report /tmp/hellomate-eval.md
```

Run a model locally, optionally comparing a prompt file or another provider:

```bash
python scripts/run_eval.py \
  --dataset evals/datasets/regression.jsonl \
  --provider ollama --model llama3.2 --base-url http://localhost:11434 \
  --prompt-version candidate-a --prompt-file prompts/candidate-a.txt \
  --compare-provider openai --compare-model gpt-4o-mini --compare-base-url https://api.openai.com --compare-api-key "$LLM_API_KEY" \
  --judge-provider openai --judge-model gpt-4o-mini --judge-base-url https://api.openai.com --judge-api-key "$LLM_API_KEY" \
  --output-json evals/reports/candidate-a.json --output-report evals/reports/candidate-a.md
```

The JSON artifact contains every reply, per-case score, hard safety failures, latency, and token usage. A hard failure (language, AI/meta leakage, required clarification, reserved privacy, unsupported commitment, or length) always fails the run and is not averaged away. `--judge-provider` adds model-assisted scores and reasons for accuracy/helpfulness, groundedness, style/persona, privacy boundary, and comparison to the reference reply. Keep judge runs local and use owner-approved cases only with `--allow-owner-approved`.

For the verified Contabo procedure, live-result interpretation, and privacy
rules, see [`docs/EVAL_LAB_AGENT_RUNBOOK.md`](../docs/EVAL_LAB_AGENT_RUNBOOK.md).

## Assistant eval (task parsing, extraction, `/pause`)

`evals/assistant/task_parsing.jsonl` holds synthetic cases for the personal assistant's pure
logic: the ru/en time grammar (every phrase of `docs/assistant/DATE_CASES.md`, recurrence,
DST, the silent-failure classes found in real use), trigger phrases and "what are my tasks?"
questions, the extraction pre-filter, validation of model output (fake replies) and the
`/pause` grammar. It needs no network and no model. The expectations are written by hand from
the document and from real failures, never copied from the code's output.

`evals/assistant/memory_filter.jsonl` covers the assistant memory write filter (WI-1.3): the
`memory_filter` suite runs the deterministic rules on the message and then validates a *recorded*
model answer (a good one, or a misbehaving one that tries to store a password, a task or an invented
fact) with the bot's own strict parser; `remember_trigger` covers the explicit "запомни …" parser.
It tests the rules and guards, not the model's judgement. `never-store` is a critical category.

`evals/assistant/web_search_prefilter.jsonl` covers the assistant web-search grounding pre-filter
(WI-3.16, ADR 0006): `needs_search` decides, on a keyword pattern alone, whether a message is a
direct ask to look something current up. No network and no model; the actual SearXNG call is the
owner's own instance and is not exercised here.

```bash
python scripts/run_assistant_eval.py --output-json /tmp/assistant-eval.json --output-report /tmp/assistant-eval.md
```

The command exits with 1 when overall accuracy is below `--min-accuracy` (default 100%) or when
**any** case in a critical category fails (`silent-failure`: a confident wrong answer;
`never-guess`: the bot must ask instead of guessing; `never-store`: a secret, task, chatter or invented
fact reached memory). Add a case for every new failure you
find; a test keeps `DATE_CASES.md` and the dataset in sync.
