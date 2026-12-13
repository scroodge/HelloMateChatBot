"""Anthropic Messages API provider (assistant pillar only, ADR 0003).

The Messages API differs from the OpenAI shape in three ways that matter here: the system
prompt is a separate ``system`` field, ``max_tokens`` is required, and the reply is a list of
content blocks. Contacts never use this provider; embeddings and transcription have no
Anthropic path, so there is deliberately no ``transcribe`` method.

The API key is only ever sent in the ``x-api-key`` header and is never logged.
"""

from __future__ import annotations

from time import monotonic

from app.models.generation import GenerationRequest, GenerationResult
from app.services.llm.http_client import ResilientHttpClient

ANTHROPIC_VERSION = "2023-06-01"


class AnthropicProvider:
    """Call the Anthropic Messages API."""

    provider_name = "anthropic"

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
        max_tokens: int,
        timeout_seconds: float = 60.0,
        max_concurrency: int = 4,
        max_retries: int = 1,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.max_tokens = max_tokens
        self._http = ResilientHttpClient(
            timeout_seconds=timeout_seconds,
            max_concurrency=max_concurrency,
            max_retries=max_retries,
        )

    def __repr__(self) -> str:  # never show the key in logs or tracebacks
        return f"AnthropicProvider(base_url={self.base_url!r}, model={self.model!r})"

    @staticmethod
    def _split_messages(messages: list[dict[str, str]]) -> tuple[str, list[dict[str, str]]]:
        """Separate system prompts from the conversation turns."""

        system = "\n\n".join(m["content"] for m in messages if m.get("role") == "system")
        turns = [
            {"role": m["role"], "content": m["content"]}
            for m in messages
            if m.get("role") in ("user", "assistant")
        ]
        return system, turns

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        started = monotonic()
        if not self.api_key:
            raise RuntimeError("ASSISTANT_LLM_API_KEY is required for the Anthropic provider.")
        system, turns = self._split_messages(request.messages)
        if not turns:
            raise RuntimeError("Anthropic requests need at least one user message.")

        payload: dict[str, object] = {
            "model": self.model,
            "max_tokens": request.max_tokens or self.max_tokens,
            "messages": turns,
        }
        if system:
            payload["system"] = system
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        response = await self._http.post(
            f"{self.base_url}/v1/messages", json=payload, headers=headers
        )
        data = response.json()

        blocks = data.get("content") or []
        text = "".join(
            block.get("text", "")
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        ).strip()
        if not text:
            raise RuntimeError("Anthropic returned an empty response.")
        usage = data.get("usage") or {}
        return GenerationResult(
            text=text,
            provider=self.provider_name,
            model=data.get("model", self.model),
            response_id=data.get("id"),
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            cached_tokens=usage.get("cache_read_input_tokens"),
            finish_reason=data.get("stop_reason"),
            latency_ms=round((monotonic() - started) * 1000),
        )

    async def complete(self, messages: list[dict[str, str]]) -> str:
        return (await self.generate(GenerationRequest(messages, "reply", None, "v1", "v1"))).text

    async def ping(self) -> int:
        """Cheap reachability check (no generation, no cost). Returns milliseconds; raises."""

        started = monotonic()
        headers = {"x-api-key": self.api_key, "anthropic-version": ANTHROPIC_VERSION}
        await self._http.get_once(f"{self.base_url}/v1/models", headers=headers)
        return round((monotonic() - started) * 1000)

    async def aclose(self) -> None:
        await self._http.aclose()

    def health(self) -> dict[str, object]:
        return self._http.health()
