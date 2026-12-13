"""OpenAI-compatible HTTP provider."""

from __future__ import annotations

from time import monotonic

from app.models.generation import GenerationRequest, GenerationResult
from app.services.llm.http_client import ResilientHttpClient


class OpenAIProvider:
    """Call an OpenAI-compatible chat completions API."""

    _STOP = ["\nКонтакт:", "\nContact:", "\nОтвет:", "\nReply:"]
    provider_name = "openai"

    @property
    def _uses_completion_tokens(self) -> bool:
        """GPT-5 rejects the legacy ``max_tokens`` Chat Completions field.

        OpenRouter and other compatible endpoints retain their existing payload
        shape, so this is intentionally limited to OpenAI's first-party API.
        """

        return self.base_url == "https://api.openai.com" and self.model.startswith("gpt-5")

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
        max_tokens: int,
        temperature: float = 0.7,
        reasoning_effort: str | None = None,
        timeout_seconds: float = 60.0,
        max_concurrency: int = 4,
        max_retries: int = 1,
        stop_sequences: tuple[str, ...] | None = None,
    ) -> None:
        # ``None`` keeps the contact defaults; the assistant passes ``()`` for no stops.
        self._stop = list(self._STOP if stop_sequences is None else stop_sequences)
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.reasoning_effort = reasoning_effort
        self._http = ResilientHttpClient(
            timeout_seconds=timeout_seconds,
            max_concurrency=max_concurrency,
            max_retries=max_retries,
        )

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        from time import monotonic

        started = monotonic()
        if not self.api_key:
            raise RuntimeError("LLM_API_KEY is required for the OpenAI provider.")

        payload = {
            "model": self.model,
            "messages": request.messages,
        }
        payload["max_completion_tokens" if self._uses_completion_tokens else "max_tokens"] = (
            request.max_tokens or self.max_tokens
        )
        if not self._uses_completion_tokens:
            payload["temperature"] = self.temperature
        elif self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        if self._stop and not self._uses_completion_tokens:
            payload["stop"] = self._stop
        headers = {"Authorization": f"Bearer {self.api_key}"}
        response = await self._http.post(
            f"{self.base_url}/v1/chat/completions", json=payload, headers=headers
        )
        data = response.json()

        choices = data.get("choices", [])
        if not choices:
            raise RuntimeError("OpenAI-compatible API returned no choices.")
        message = choices[0].get("message", {})
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("OpenAI-compatible API returned an empty response.")
        usage = data.get("usage") or {}
        choice = choices[0]
        details = usage.get("prompt_tokens_details") or {}
        return GenerationResult(
            text=content.strip(),
            provider=self.provider_name,
            model=data.get("model", self.model),
            response_id=data.get("id"),
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            cached_tokens=details.get("cached_tokens"),
            finish_reason=choice.get("finish_reason"),
            latency_ms=round((monotonic() - started) * 1000),
        )

    async def complete(self, messages: list[dict[str, str]]) -> str:
        return (await self.generate(GenerationRequest(messages, "reply", None, "v1", "v1"))).text

    async def transcribe(self, audio_bytes: bytes, model: str = "whisper-1") -> str:
        if not self.api_key:
            raise RuntimeError("LLM_API_KEY is required for OpenAI transcription.")

        files = {"file": ("voice.ogg", audio_bytes, "audio/ogg")}
        data = {"model": model}
        headers = {"Authorization": f"Bearer {self.api_key}"}
        response = await self._http.post(
            f"{self.base_url}/v1/audio/transcriptions", data=data, files=files, headers=headers
        )
        payload = response.json()
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError("OpenAI transcription returned empty text.")
        return text.strip()

    async def ping(self) -> int:
        """Cheap reachability check (no generation, no cost). Returns milliseconds; raises."""

        started = monotonic()
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        await self._http.get_once(f"{self.base_url}/v1/models", headers=headers)
        return round((monotonic() - started) * 1000)

    async def aclose(self) -> None:
        await self._http.aclose()

    def health(self) -> dict[str, object]:
        return self._http.health()
