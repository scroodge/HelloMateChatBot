"""Assistant web-search grounding (WI-3.16): the pre-filter, the SearXNG client, formatting."""

from __future__ import annotations

import httpx
import pytest

from app.services.web_search_service import SearchResult, WebSearchService, needs_search

BASE_URL = "http://searxng:8080"


# -- the pre-filter ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "найди в интернете последние новости про Java",
        "поищи в интернете отзывы на этот отель",
        "погугли, как называется этот фильм",
        "что нового про новый айфон",
        "последние новости о рынке",
        "какой сейчас курс доллара",
        "сколько сейчас стоит биткоин",
        "когда выходит новый сезон сериала",
        "search the web for the latest news on this",
        "please look up the current price of gold",
        "what's new with the project",
    ],
)
def test_needs_search_matches_a_direct_ask_to_look_something_current_up(text) -> None:
    assert needs_search(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "привет как дела",
        "напомни завтра позвонить маме",
        "мою дочь зовут Варя",
        "что ты умеешь?",
        "какая погода в Минске",  # weather has its own pre-filter, not this one
        "я не ем мясо",
    ],
)
def test_needs_search_ignores_ordinary_chat(text) -> None:
    assert needs_search(text) is False


# -- the client ------------------------------------------------------------------------------


def make_service(**kwargs) -> WebSearchService:
    return WebSearchService(base_url=BASE_URL, **kwargs)


def test_a_service_with_no_base_url_is_disabled() -> None:
    service = WebSearchService(base_url="")
    assert service.enabled is False


def test_a_configured_service_is_enabled_and_trims_a_trailing_slash() -> None:
    service = WebSearchService(base_url="http://searxng:8080/")
    assert service.enabled is True and service.base_url == "http://searxng:8080"


@pytest.mark.asyncio
async def test_a_disabled_service_never_calls_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def fail(**kwargs):
        nonlocal called
        called = True
        raise AssertionError("must not be called")

    monkeypatch.setattr(httpx, "AsyncClient", fail)
    assert await WebSearchService(base_url="").search("что угодно") == []
    assert called is False


@pytest.mark.asyncio
async def test_a_blank_query_never_calls_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(**kwargs):
        raise AssertionError("must not be called")

    monkeypatch.setattr(httpx, "AsyncClient", fail)
    assert await make_service().search("   ") == []


def _client_returning(payload: object, *, status_error: Exception | None = None):
    class Response:
        def raise_for_status(self) -> None:
            if status_error:
                raise status_error

        def json(self) -> object:
            return payload

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def get(self, url: str, params: dict[str, object]):
            self.url, self.params = url, params
            return Response()

    return Client()


@pytest.mark.asyncio
async def test_search_returns_parsed_results_with_snippet_and_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client_returning(
        {
            "results": [
                {
                    "title": "Test - Wikipedia",
                    "url": "https://en.wikipedia.org/wiki/Test",
                    "content": "Look up test, testing, Test, or TEST in Wiktionary.",
                }
            ]
        }
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    results = await make_service().search("test")
    assert results == [
        SearchResult(
            title="Test - Wikipedia",
            url="https://en.wikipedia.org/wiki/Test",
            snippet="Look up test, testing, Test, or TEST in Wiktionary.",
        )
    ]
    assert client.url == f"{BASE_URL}/search"
    assert client.params == {"q": "test", "format": "json"}


@pytest.mark.asyncio
async def test_search_caps_at_top_k_and_keeps_the_searxng_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [{"title": f"Result {i}", "url": f"https://example.com/{i}"} for i in range(5)]
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: _client_returning({"results": rows}))
    results = await make_service(top_k=2).search("test")
    assert [r.title for r in results] == ["Result 0", "Result 1"]


@pytest.mark.asyncio
async def test_search_truncates_a_long_snippet(monkeypatch: pytest.MonkeyPatch) -> None:
    long_content = "слово " * 100
    rows = [{"title": "T", "url": "https://example.com", "content": long_content}]
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: _client_returning({"results": rows}))
    (result,) = await make_service().search("test")
    assert len(result.snippet) == 300 and result.snippet.endswith("…")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        {"url": "https://example.com"},  # no title
        {"title": "T"},  # no url
        {"title": "", "url": "https://example.com"},
        {"title": "T", "url": ""},
        {"title": 42, "url": "https://example.com"},
        "not a dict",
    ],
)
async def test_a_malformed_result_row_is_dropped_not_crashed_on(
    monkeypatch: pytest.MonkeyPatch, row
) -> None:
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: _client_returning({"results": [row]})
    )
    assert await make_service().search("test") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"results": "not a list"}, {}, "not a dict", None, []])
async def test_an_unexpected_response_shape_is_empty_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, payload
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: _client_returning(payload))
    assert await make_service().search("test") == []


@pytest.mark.asyncio
async def test_a_network_or_http_error_is_empty_not_a_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = httpx.HTTPStatusError("500", request=None, response=None)
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: _client_returning({}, status_error=error)
    )
    assert await make_service().search("test") == []

    def boom(**kwargs):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(httpx, "AsyncClient", boom)
    assert await make_service().search("test") == []


# -- context formatting --------------------------------------------------------------------


def test_context_lines_show_the_title_snippet_and_source_url() -> None:
    results = [
        SearchResult(title="Курс доллара", url="https://example.com/usd", snippet="3.2 BYN"),
        SearchResult(title="Без сниппета", url="https://example.com/x", snippet=""),
    ]
    assert WebSearchService.context_lines(results) == [
        "Курс доллара — 3.2 BYN (https://example.com/usd)",
        "Без сниппета (https://example.com/x)",
    ]
