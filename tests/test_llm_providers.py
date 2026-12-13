"""Tests for LLM providers with mocked HTTP."""

from __future__ import annotations

import httpx
import pytest

from app.models.generation import GenerationRequest
from app.services.llm.http_client import ProviderRequestError
from app.services.llm.ollama_provider import OllamaProvider
from app.services.llm.openai_provider import OpenAIProvider


@pytest.mark.asyncio
async def test_ollama_provider_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = OllamaProvider("http://ollama", "llama3.2", 128)

    class MockResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"message": {"content": "Hello from Ollama"}}

    class MockClient:
        async def __aenter__(self) -> MockClient:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def post(self, url: str, json: dict[str, object]) -> MockResponse:
            assert url.endswith("/api/chat")
            return MockResponse()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    result = await provider.complete([{"role": "user", "content": "Hi"}])
    assert result == "Hello from Ollama"


@pytest.mark.asyncio
async def test_openai_provider_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = OpenAIProvider("https://api.openai.com", "gpt-4o-mini", "secret", 128)

    class MockResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"choices": [{"message": {"content": "Hello from OpenAI"}}]}

    class MockClient:
        async def __aenter__(self) -> MockClient:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def post(
            self,
            url: str,
            json: dict[str, object],
            headers: dict[str, str],
        ) -> MockResponse:
            assert url.endswith("/v1/chat/completions")
            assert headers["Authorization"] == "Bearer secret"
            assert json["max_tokens"] == 128
            assert "max_completion_tokens" not in json
            assert json["temperature"] == provider.temperature
            assert json["stop"] == provider._STOP
            return MockResponse()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    result = await provider.complete([{"role": "user", "content": "Hi"}])
    assert result == "Hello from OpenAI"


@pytest.mark.asyncio
async def test_openai_gpt5_provider_uses_max_completion_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenAIProvider(
        "https://api.openai.com",
        "gpt-5-mini",
        "secret",
        128,
        reasoning_effort="minimal",
    )

    class MockResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"choices": [{"message": {"content": "Hello from GPT-5"}}]}

    class MockClient:
        async def __aenter__(self) -> MockClient:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def post(
            self,
            url: str,
            json: dict[str, object],
            headers: dict[str, str],
        ) -> MockResponse:
            assert url.endswith("/v1/chat/completions")
            assert headers["Authorization"] == "Bearer secret"
            assert json["max_completion_tokens"] == 128
            assert "max_tokens" not in json
            assert "temperature" not in json
            assert "stop" not in json
            assert json["reasoning_effort"] == "minimal"
            return MockResponse()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    result = await provider.complete([{"role": "user", "content": "Hi"}])
    assert result == "Hello from GPT-5"


@pytest.mark.asyncio
async def test_provider_retries_temporary_network_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = OllamaProvider("http://ollama", "llama3.2", 128, max_retries=1)
    calls = 0

    class MockResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"message": {"content": "Recovered"}}

    class MockClient:
        async def post(self, url: str, json: dict[str, object]) -> MockResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.ConnectError("connection refused")
            return MockResponse()

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    monkeypatch.setattr("app.services.llm.http_client.asyncio.sleep", no_sleep)

    result = await provider.complete([{"role": "user", "content": "Hi"}])

    assert result == "Recovered"
    assert calls == 2
    assert provider.health()["available"] is True


@pytest.mark.asyncio
async def test_provider_does_not_retry_permanent_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenAIProvider("https://api.openai.com", "gpt-4o-mini", "secret", 128, max_retries=2)
    calls = 0

    class MockClient:
        async def post(
            self, url: str, json: dict[str, object], headers: dict[str, str]
        ) -> httpx.Response:
            nonlocal calls
            calls += 1
            request = httpx.Request("POST", url)
            return httpx.Response(401, request=request)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())

    with pytest.raises(ProviderRequestError) as error:
        await provider.complete([{"role": "user", "content": "Hi"}])

    assert error.value.retryable is False
    assert error.value.status_code == 401
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", ["https://openrouter.ai/api", "https://openrouter.ai/api/"])
async def test_openai_provider_openrouter_base_url(
    monkeypatch: pytest.MonkeyPatch, base_url: str
) -> None:
    """OpenRouter is reached through the OpenAI provider with base URL ``.../api``."""

    provider = OpenAIProvider(base_url, "openai/gpt-5-mini", "secret", 128)
    seen: dict[str, object] = {}

    class MockResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"choices": [{"message": {"content": "Hello from OpenRouter"}}]}

    class MockClient:
        async def post(
            self, url: str, json: dict[str, object], headers: dict[str, str]
        ) -> MockResponse:
            seen.update(url=url, headers=headers, json=json)
            return MockResponse()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    assert await provider.complete([{"role": "user", "content": "Hi"}]) == "Hello from OpenRouter"
    assert seen["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert seen["headers"] == {"Authorization": "Bearer secret"}
    # Only first-party OpenAI switches to max_completion_tokens; OpenRouter keeps max_tokens.
    payload = seen["json"]
    assert payload["model"] == "openai/gpt-5-mini"
    assert payload["max_tokens"] == 128
    assert "max_completion_tokens" not in payload


# -- Anthropic provider and stop sequences (WI-1.1) ------------------------------------------


def _fake_http(monkeypatch: pytest.MonkeyPatch, body: dict, status: int = 200) -> dict:
    seen: dict = {}

    class MockClient:
        async def post(self, url: str, json: dict, headers: dict) -> httpx.Response:
            seen.update(url=url, json=json, headers=headers)
            return httpx.Response(status, request=httpx.Request("POST", url), json=body)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    return seen


@pytest.mark.asyncio
async def test_anthropic_request_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.llm.anthropic_provider import AnthropicProvider

    seen = _fake_http(monkeypatch, {"content": [{"type": "text", "text": "Привет"}], "usage": {}})
    provider = AnthropicProvider("https://api.anthropic.com/", "claude-x", "sk-test", 700)
    messages = [
        {"role": "system", "content": "Ты учитель."},
        {"role": "system", "content": "Отвечай кратко."},
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "Hello"},
        {"role": "user", "content": "Bye"},
    ]
    assert await provider.complete(messages) == "Привет"
    assert seen["url"] == "https://api.anthropic.com/v1/messages"
    assert seen["headers"] == {
        "x-api-key": "sk-test",
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    payload = seen["json"]
    assert payload["model"] == "claude-x" and payload["max_tokens"] == 700
    assert payload["system"] == "Ты учитель.\n\nОтвечай кратко."  # system prompts are separate
    assert [m["role"] for m in payload["messages"]] == ["user", "assistant", "user"]
    assert (
        "temperature" not in payload and "stop" not in payload and "stop_sequences" not in payload
    )


@pytest.mark.asyncio
async def test_anthropic_without_a_system_prompt_omits_the_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.llm.anthropic_provider import AnthropicProvider

    seen = _fake_http(monkeypatch, {"content": [{"type": "text", "text": "ok"}]})
    await AnthropicProvider("https://api.anthropic.com", "m", "k", 10).complete(
        [{"role": "user", "content": "hi"}]
    )
    assert "system" not in seen["json"]


@pytest.mark.asyncio
async def test_anthropic_parses_blocks_usage_and_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.models.generation import GenerationRequest
    from app.services.llm.anthropic_provider import AnthropicProvider

    body = {
        "id": "msg_1",
        "model": "claude-x-2026",
        "content": [
            {"type": "thinking", "thinking": "скрыто"},
            {"type": "text", "text": "Часть 1. "},
            {"type": "text", "text": "Часть 2."},
        ],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 12, "output_tokens": 5, "cache_read_input_tokens": 3},
    }
    _fake_http(monkeypatch, body)
    provider = AnthropicProvider("https://api.anthropic.com", "claude-x", "k", 100)
    result = await provider.generate(
        GenerationRequest([{"role": "user", "content": "hi"}], "assistant", 1, "v1", "v1")
    )
    assert result.text == "Часть 1. Часть 2."  # only text blocks
    assert (result.provider, result.model, result.response_id) == (
        "anthropic",
        "claude-x-2026",
        "msg_1",
    )
    assert (result.input_tokens, result.output_tokens, result.cached_tokens) == (12, 5, 3)
    assert result.finish_reason == "end_turn"


@pytest.mark.asyncio
async def test_anthropic_rejects_bad_requests_and_empty_replies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.llm.anthropic_provider import AnthropicProvider

    seen = _fake_http(monkeypatch, {"content": []})
    provider = AnthropicProvider("https://api.anthropic.com", "m", "k", 10)
    with pytest.raises(RuntimeError, match="empty"):
        await provider.complete([{"role": "user", "content": "hi"}])
    with pytest.raises(RuntimeError, match="at least one user"):
        await provider.complete([{"role": "system", "content": "only system"}])
    seen.clear()
    with pytest.raises(RuntimeError, match="API_KEY"):
        await AnthropicProvider("https://api.anthropic.com", "m", "", 10).complete(
            [{"role": "user", "content": "hi"}]
        )
    assert seen == {}  # no request was sent without a key


@pytest.mark.asyncio
async def test_anthropic_auth_error_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.llm.anthropic_provider import AnthropicProvider

    calls = 0

    class MockClient:
        async def post(self, url: str, json: dict, headers: dict) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(401, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    provider = AnthropicProvider("https://api.anthropic.com", "m", "k", 10, max_retries=2)
    with pytest.raises(ProviderRequestError) as exc_info:
        await provider.complete([{"role": "user", "content": "hi"}])
    assert calls == 1 and exc_info.value.retryable is False


def test_anthropic_hides_its_key_and_has_no_transcription() -> None:
    from app.services.llm.anthropic_provider import AnthropicProvider

    provider = AnthropicProvider("https://api.anthropic.com", "claude-x", "sk-very-secret", 10)
    assert "sk-very-secret" not in repr(provider) and "sk-very-secret" not in str(
        vars(provider)["base_url"]
    )
    assert not hasattr(provider, "transcribe")  # voice has no Anthropic path


@pytest.mark.asyncio
async def test_ollama_stop_sequences_default_for_contacts_and_none_for_the_assistant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict = {}

    class MockClient:
        async def post(self, url: str, json: dict) -> httpx.Response:
            seen["options"] = json["options"]
            body = {"message": {"content": "ok"}}
            return httpx.Response(200, request=httpx.Request("POST", url), json=body)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    await OllamaProvider("http://o", "m", 10).complete([{"role": "user", "content": "hi"}])
    assert seen["options"]["stop"] == OllamaProvider._STOP
    await OllamaProvider("http://o", "m", 10, stop_sequences=()).complete(
        [{"role": "user", "content": "hi"}]
    )
    assert "stop" not in seen["options"]
    await OllamaProvider("http://o", "m", 10, stop_sequences=("STOP",)).complete(
        [{"role": "user", "content": "hi"}]
    )
    assert seen["options"]["stop"] == ["STOP"]


@pytest.mark.asyncio
async def test_openai_stop_sequences_default_for_contacts_and_none_for_the_assistant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict = {}

    class MockClient:
        async def post(self, url: str, json: dict, headers: dict) -> httpx.Response:
            seen["json"] = json
            body = {"choices": [{"message": {"content": "ok"}}]}
            return httpx.Response(200, request=httpx.Request("POST", url), json=body)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    contacts = OpenAIProvider("https://api.openai.com", "gpt-4o-mini", "k", 10)
    await contacts.complete([{"role": "user", "content": "hi"}])
    assert seen["json"]["stop"] == OpenAIProvider._STOP
    assistant = OpenAIProvider("https://api.openai.com", "gpt-4o-mini", "k", 10, stop_sequences=())
    await assistant.complete([{"role": "user", "content": "hi"}])
    assert "stop" not in seen["json"]


def _generation_request() -> GenerationRequest:
    return GenerationRequest([{"role": "user", "content": "hi"}], "reply", None, "v1", "v1")


@pytest.mark.asyncio
async def test_ollama_model_resolver_switches_the_requested_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict = {}

    class MockClient:
        async def post(self, url: str, json: dict) -> httpx.Response:
            seen["json"] = json
            return httpx.Response(
                200, request=httpx.Request("POST", url), json={"message": {"content": "ok"}}
            )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    provider = OllamaProvider(
        "http://o",
        "qwen2.5:14b",
        10,
        model_resolver=lambda: "qwen3.5:9b-offtech-16k",
    )
    result = await provider.generate(_generation_request())
    assert seen["json"]["model"] == "qwen3.5:9b-offtech-16k"
    assert result.model == "qwen3.5:9b-offtech-16k"


@pytest.mark.asyncio
async def test_ollama_model_resolver_failure_falls_back_to_the_configured_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict = {}

    class MockClient:
        async def post(self, url: str, json: dict) -> httpx.Response:
            seen["json"] = json
            return httpx.Response(
                200, request=httpx.Request("POST", url), json={"message": {"content": "ok"}}
            )

    def broken() -> str:
        raise RuntimeError("db is gone")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    result = await OllamaProvider("http://o", "llama3.2", 10, model_resolver=broken).generate(
        _generation_request()
    )
    assert seen["json"]["model"] == "llama3.2"
    assert result.model == "llama3.2"


@pytest.mark.asyncio
async def test_ollama_think_flag_is_sent_only_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict] = []

    class MockClient:
        async def post(self, url: str, json: dict) -> httpx.Response:
            seen.append(json)
            return httpx.Response(
                200, request=httpx.Request("POST", url), json={"message": {"content": "ok"}}
            )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    await OllamaProvider("http://o", "m", 10, think=False).generate(_generation_request())
    await OllamaProvider("http://o", "m", 10).generate(_generation_request())
    await OllamaProvider("http://o", "m", 10, think=True).generate(_generation_request())
    assert seen[0]["think"] is False
    assert "think" not in seen[1]
    assert seen[2]["think"] is True


@pytest.mark.asyncio
async def test_ollama_lists_tags_and_detects_a_missing_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MockClient:
        async def get(self, url: str, **kwargs) -> httpx.Response:
            assert url.endswith("/api/tags")
            body = {"models": [{"name": "b:1"}, {"name": "a:1"}, {"model": "a:1"}, {"bad": 1}]}
            return httpx.Response(200, request=httpx.Request("GET", url), json=body)

        async def post(self, url: str, json: dict) -> httpx.Response:
            assert url.endswith("/api/show")
            if json["model"] == "missing:1":
                return httpx.Response(
                    404, request=httpx.Request("POST", url), json={"error": "not found"}
                )
            return httpx.Response(200, request=httpx.Request("POST", url), json={"details": {}})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    provider = OllamaProvider("http://o", "m", 10)
    assert await provider.list_models() == ["a:1", "b:1"]
    assert await provider.model_exists("a:1") is True
    assert await provider.model_exists("missing:1") is False


@pytest.mark.asyncio
async def test_ollama_request_overrides_the_output_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OllamaProvider("http://ollama", "llama3.2", 128)
    payloads: list[dict[str, object]] = []

    class MockResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"message": {"content": "ok"}}

    class MockClient:
        async def __aenter__(self) -> MockClient:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def post(self, url: str, json: dict[str, object]) -> MockResponse:
            payloads.append(json)
            return MockResponse()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: MockClient())
    messages = [{"role": "user", "content": "Hi"}]
    await provider.generate(GenerationRequest(messages, "gift", None, "gift-v1", "v1", 1600))
    await provider.generate(GenerationRequest(messages, "reply", None, "v1", "v1"))

    assert payloads[0]["options"]["num_predict"] == 1600
    assert payloads[1]["options"]["num_predict"] == 128


@pytest.mark.asyncio
async def test_service_forwards_the_per_call_output_limit() -> None:
    from app.models.generation import GenerationResult
    from app.services.llm import LLMService

    class Recorder:
        request: GenerationRequest | None = None

        async def generate(self, request: GenerationRequest) -> GenerationResult:
            self.request = request
            return GenerationResult("ok", "fake", "fake", None, None, None, None, None, 0)

    recorder = Recorder()
    service = LLMService(recorder)

    await service.complete([{"role": "user", "content": "Hi"}], purpose="gift", max_tokens=1600)

    assert recorder.request is not None
    assert recorder.request.max_tokens == 1600
    assert recorder.request.purpose == "gift"
