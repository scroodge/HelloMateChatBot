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
  `ASSISTANT_LLM_BASE_URL`, `ASSISTANT_LLM_MODEL`, `ASSISTANT_LLM_API_KEY`, optional
  `ASSISTANT_LLM_MAX_TOKENS` and `ASSISTANT_LLM_FALLBACK_*`. Inheritance is **group-wise**:
  none of provider/base URL/model/key set → the global group is used unchanged; any set →
  the group is explicit, provider and model are required (configuration error otherwise), so
  an `anthropic` provider can never inherit an Ollama URL or model. The global fallback is
  **not** inherited by the assistant (it could be a cloud provider chosen for contacts).
- Contact pipelines keep using the global settings; their default stays local.
- Providers: `ollama`, `openai` (also OpenRouter and other OpenAI-compatible services via
  `*_BASE_URL`; the provider posts to `{base_url}/v1/chat/completions`, so OpenRouter's base
  URL is `https://openrouter.ai/api`), and a new `anthropic` provider for direct Claude API,
  **allowed only for the assistant pillar** (embeddings and transcription have no Anthropic
  path). Today `LLM_PROVIDER` is not validated (any value other than `openai` means Ollama):
  add validation `ollama|openai` for the global setting and `ollama|openai|anthropic` for the
  assistant. The contact-specific stop sequences in the providers become a constructor
  parameter (unchanged default for contacts, none for the assistant).
- API keys live only in environment variables, never in the database or Mini App.
- A model **tag** is not a secret: the owner may switch the Ollama chat model from the Mini
  App (global bot setting `llm_model`, read through `LlmModelSettings` with a short TTL cache).
  `LLM_MODEL` stays the default; the override applies to contacts and — only while the
  assistant inherits the global group — to the assistant. Base URLs, keys and the embedding
  model remain environment-only (an embedding change invalidates its index).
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
