"""Assistant web-search grounding via a self-hosted SearXNG instance (WI-3.16, ADR 0006).

Not an agentic tool call: a direct lookup for something the owner asked about this turn, the same
shape as ``weather_service.py`` for contacts. A cheap keyword pre-filter (``needs_search``) decides
whether to call the backend at all, so ordinary chat never triggers a network call, and the result
is injected as a plain context block (``assistant_context.py``) the model is told to cite, never as
an autonomous action it took on its own.

SearXNG is the owner's own instance (see ADR 0006 for the deployment runbook); this module is only
an HTTP client to its JSON API (``?format=json``, off by default in SearXNG until the owner enables
it in ``settings.yml``). When ``base_url`` is empty the feature is off: every call returns
immediately with no network access, the same graceful-degradation shape as
``AssistantMemoryService`` with no embedding service configured.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

DEFAULT_TOP_K = 3
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_SNIPPET_CHARS = 300

# A direct ask for something current the assistant cannot already know: news, prices, schedules,
# or an explicit "look it up". Deliberately narrow — weather has its own pre-filter already — so
# ordinary chat never triggers a network call.
_SEARCH_QUERY_PATTERN = re.compile(
    r"(найди\s+в\s+интернете|поищи\s+в\s+интернете|погугли|загугли|найди\s+информаци\w*|"
    r"найди\s+новост\w*|что\s+нового\s+(?:про|о|об)|последние\s+новости|"
    r"сколько\s+сейчас\s+сто[иі]т|какой\s+сейчас\s+курс|курс\s+валют|"
    r"когда\s+выходит|когда\s+выйдет|когда\s+состоится|актуальн\w+\s+цен\w*|"
    r"search\s+(?:the\s+)?(?:web|internet)\s+for|\blook\s+up\b|latest\s+news|"
    r"current\s+price|what'?s\s+new\s+(?:with|about))",
    re.IGNORECASE,
)


def needs_search(text: str) -> bool:
    """Cheap pre-filter: True only for a direct ask to look something current up."""

    return _SEARCH_QUERY_PATTERN.search(text) is not None


@dataclass(frozen=True, slots=True)
class SearchResult:
    title: str
    url: str
    snippet: str


class WebSearchService:
    def __init__(
        self,
        *,
        base_url: str,
        top_k: int = DEFAULT_TOP_K,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.top_k = top_k
        self.timeout_seconds = timeout_seconds

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    async def search(self, query: str) -> list[SearchResult]:
        """The top results for ``query``, or ``[]`` when off or the backend fails or is empty."""

        text = query.strip()
        if not self.enabled or not text:
            return []
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.get(
                    f"{self.base_url}/search", params={"q": text, "format": "json"}
                )
                response.raise_for_status()
                data = response.json()
        except Exception:
            logger.warning("Web search failed for a query", exc_info=True)
            return []
        rows = data.get("results") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return []
        results = (self._parse(row) for row in rows[: self.top_k])
        return [result for result in results if result is not None]

    @staticmethod
    def _parse(row: object) -> SearchResult | None:
        if not isinstance(row, dict):
            return None
        title, url = row.get("title"), row.get("url")
        if (
            not isinstance(title, str)
            or not isinstance(url, str)
            or not title.strip()
            or not url.strip()
        ):
            return None
        snippet = row.get("content")
        snippet = " ".join(snippet.split()) if isinstance(snippet, str) else ""
        if len(snippet) > MAX_SNIPPET_CHARS:
            snippet = snippet[: MAX_SNIPPET_CHARS - 1] + "…"
        return SearchResult(title=" ".join(title.split()), url=url.strip(), snippet=snippet)

    @staticmethod
    def context_lines(results: list[SearchResult]) -> list[str]:
        """One line per result for the context block: title and snippet, with its source URL."""

        return [
            f"{r.title} — {r.snippet} ({r.url})" if r.snippet else f"{r.title} ({r.url})"
            for r in results
        ]
