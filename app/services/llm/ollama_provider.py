"""Ollama HTTP provider."""

from __future__ import annotations

import logging
from collections.abc import Callable
from time import monotonic

import httpx

from app.models.generation import GenerationRequest, GenerationResult
from app.services.llm.http_client import ResilientHttpClient

logger = logging.getLogger(__name__)


class OllamaProvider:
    """Call a local or remote Ollama server."""

    # Stop the model from continuing into a fabricated next turn. The few-shot
    # block and labelled context can otherwise tempt a weak model to keep going
    # ("Контакт: …" / "Ответ: …") or emit meta-instructions to itself.
    _STOP = ["\nКонтакт:", "\nContact:", "\nОтвет:", "\nReply:"]
    provider_name = "ollama"

    def __init__(
        self,
        base_url: str,
        model: str,
        max_tokens: int,
        temperature: float = 0.7,
        timeout_seconds: float = 60.0,
        max_concurrency: int = 4,
        max_retries: int = 1,
        stop_sequences: tuple[str, ...] | None = None,
        model_resolver: Callable[[], str] | None = None,
        think: bool | None = None,
    ) -> None:
        # ``None`` keeps the contact defaults; the assistant passes ``()`` for no stops.
        self._stop = list(self._STOP if stop_sequences is None else stop_sequences)
        self.base_url = base_url.rstrip("/")
        self.model = model
        # The owner can switch the model in the Mini App (see LlmModelSettings); the resolver
        # reads that choice per generation so no restart or provider rebuild is needed.
        self._model_resolver = model_resolver
        # ``None`` leaves the server default; ``False`` disables hidden reasoning explicitly.
        self.think = think
        self.max_tokens = max_tokens
        self.temperature = temperature
        self._http = ResilientHttpClient(
            timeout_seconds=timeout_seconds,
            max_concurrency=max_concurrency,
            max_retries=max_retries,
        )

    def resolve_model(self) -> str:
        """Return the model for the next request, falling back to the configured one."""

        if self._model_resolver is None:
            return self.model
        try:
            return self._model_resolver() or self.model
        except Exception:
            logger.warning("Model resolver failed; using %s.", self.model, exc_info=True)
            return self.model

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        started = monotonic()
        model = self.resolve_model()
        payload = {
            "model": model,
            "messages": request.messages,
            "stream": False,
            "options": {
                "num_predict": request.max_tokens or self.max_tokens,
                "temperature": self.temperature,
            },
        }
        if self.think is not None:
            payload["think"] = self.think
        if self._stop:
            payload["options"]["stop"] = self._stop
        response = await self._http.post(f"{self.base_url}/api/chat", json=payload)
        data = response.json()
        message = data.get("message", {})
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("Ollama returned an empty response.")
        return GenerationResult(
            text=content.strip(),
            provider=self.provider_name,
            model=model,
            response_id=None,
            input_tokens=data.get("prompt_eval_count"),
            output_tokens=data.get("eval_count"),
            cached_tokens=None,
            finish_reason=data.get("done_reason"),
            latency_ms=round((monotonic() - started) * 1000),
        )

    async def complete(self, messages: list[dict[str, str]]) -> str:
        return (await self.generate(GenerationRequest(messages, "reply", None, "v1", "v1"))).text

    async def transcribe(self, audio_bytes: bytes, model: str = "whisper") -> str:
        files = {"file": ("voice.ogg", audio_bytes, "audio/ogg")}
        data = {"model": model}
        response = await self._http.post(f"{self.base_url}/api/transcribe", data=data, files=files)
        payload = response.json()
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError("Ollama transcription returned empty text.")
        return text.strip()

    async def list_models(self) -> list[str]:
        """Return the model tags the server offers (used by the Mini App picker)."""

        response = await self._http.get_once(f"{self.base_url}/api/tags")
        data = response.json()
        names: list[str] = []
        for item in data.get("models") or []:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("model")
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
        return sorted(set(names))

    async def model_exists(self, model: str) -> bool:
        """Return whether the server knows this tag. Network failures propagate."""

        try:
            await self._http.post_once(f"{self.base_url}/api/show", json={"model": model})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return False
            raise
        return True

    async def ping(self) -> int:
        """Cheap reachability check (no generation, no cost). Returns milliseconds; raises."""

        started = monotonic()
        await self._http.get_once(f"{self.base_url}/api/tags")
        return round((monotonic() - started) * 1000)

    async def aclose(self) -> None:
        await self._http.aclose()

    def health(self) -> dict[str, object]:
        return self._http.health()
