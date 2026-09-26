# 0003. Separate LLM provider settings per pillar

Status: accepted (2026-09-26)

## Context

`LLM_PROVIDER` is global (chat, embeddings, transcription) with an optional global
fallback. The owner will test the assistant on a local model and keep the option to
use API providers (ChatGPT/OpenAI, Claude, OpenRouter). A global switch to a cloud
provider would also send private contact data to that provider, which contradicts the
privacy defaults in `AGENTS.md`.

`AssistantService` already receives its own `llm_service`, so the wiring seam exists.

## Decision

- Add optional assistant-specific settings: `ASSISTANT_LLM_PROVIDER`,
  `ASSISTANT_LLM_BASE_URL`, `ASSISTANT_LLM_MODEL`, `ASSISTANT_LLM_API_KEY`,
  optional `ASSISTANT_LLM_FALLBACK_*`. Empty values inherit the global settings.
- Contact pipelines keep using the global settings; their default stays local.
- Providers: `ollama`, `openai` (also OpenRouter and other OpenAI-compatible services via
  `*_BASE_URL`), and a new `anthropic` provider for direct Claude API.
- API keys live only in environment variables, never in the database or Mini App.
- Embeddings stay on the global embedding model unless a separate assistant embedding
  model is configured; changing an embedding model invalidates its index (re-embed).
- LLM trace `purpose` values for assistant work: `assistant`, `assistant_memory_filter`,
  `assistant_task_parse`, `assistant_heartbeat_text`.
- Privacy guard: contact-derived signals may enter assistant prompts only if the
  assistant provider is local, or the owner explicitly enabled an opt-in setting.

## Consequences

- The owner can run a stronger cloud model for the assistant without exposing contacts.
- `build_llm_provider` gains a pillar parameter; tests cover inheritance and isolation.
- Two provider instances mean two concurrency gates (`LLM_MAX_CONCURRENCY` applies per
  provider instance).
