"""Web search over free providers with fallback.

Providers are tried in ``SEARCH_PROVIDERS`` order until one returns results:

- ``searxng``: a self-hosted SearXNG metasearch (``SEARXNG_URL``), free and
  fastest (about 1 s).
- ``ddgs``: the DDGS metasearch library (DuckDuckGo, Bing, Yahoo, ...), free,
  no key, a few seconds per query.
- ``tavily`` / ``brave``: APIs with a free monthly allowance; used only when
  their key is set.

A provider that fails or rate-limits is skipped for
``SEARCH_PROVIDER_COOLDOWN_SECONDS``, so one blocked engine doesn't slow every
query. Results are cached per query for ``SEARCH_CACHE_TTL_SECONDS``.
"""

from __future__ import annotations

from collections import OrderedDict
import logging
import threading
import time
from typing import Any, Callable, Optional

import requests

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.usage import count_call

logger = logging.getLogger(__name__)

SearchResult = dict[str, str]
# (query, num_results, page) -> results; raises on failure.
Provider = Callable[[str, int, int], list[SearchResult]]

# Usage counter for each provider (see usage.CALL_PRICES).
USAGE_KIND = {
    "searxng": "free_searches",
    "ddgs": "free_searches",
    "tavily": "tavily_searches",
    "brave": "brave_searches",
}
CACHE_SIZE = 2000
# DDGS scrapes public engines, which block bursts from one IP.
_ddgs_slots = threading.BoundedSemaphore(2)


class ProviderUnavailable(Exception):
    """The provider isn't configured (no key/URL); try the next one silently."""


def _result(title: Any, link: Any, snippet: Any) -> SearchResult:
    return {"title": str(title or ""), "link": str(link or ""), "snippet": str(snippet or "")[:300]}


def _searxng(query: str, num_results: int, page: int) -> list[SearchResult]:
    settings = get_settings()
    if not settings.SEARXNG_URL:
        raise ProviderUnavailable("SEARXNG_URL is not set")
    response = requests.get(
        f"{settings.SEARXNG_URL.rstrip('/')}/search",
        params={"q": query, "format": "json", "pageno": page},
        timeout=settings.SEARCH_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload = response.json()
    results = [_result(r.get("title"), r.get("url"), r.get("content")) for r in payload.get("results", [])]
    if not results and payload.get("unresponsive_engines"):
        # Every engine behind SearXNG failed (blocked or rate-limited).
        raise RuntimeError(f"SearXNG engines unresponsive: {payload['unresponsive_engines']}")
    return results[:num_results]


def _ddgs(query: str, num_results: int, page: int) -> list[SearchResult]:
    from ddgs import DDGS
    from ddgs.exceptions import DDGSException

    settings = get_settings()
    with _ddgs_slots:
        try:
            items = DDGS(timeout=settings.SEARCH_TIMEOUT_SECONDS).text(
                query, max_results=num_results, page=page, backend=settings.DDGS_BACKEND
            )
        except DDGSException as exc:
            # DDGS reports an empty result set as an exception.
            if "no results" in str(exc).lower():
                return []
            raise
    return [_result(r.get("title"), r.get("href"), r.get("body")) for r in items or []]


def _tavily(query: str, num_results: int, page: int) -> list[SearchResult]:
    settings = get_settings()
    if not settings.TAVILY_API_KEY:
        raise ProviderUnavailable("TAVILY_API_KEY is not set")
    if page > 1:
        return []  # Tavily has no result pages
    response = requests.post(
        "https://api.tavily.com/search",
        json={"query": query, "max_results": min(num_results, 20)},
        headers={"Authorization": f"Bearer {settings.TAVILY_API_KEY}"},
        timeout=settings.SEARCH_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return [_result(r.get("title"), r.get("url"), r.get("content")) for r in response.json().get("results", [])]


def _brave(query: str, num_results: int, page: int) -> list[SearchResult]:
    settings = get_settings()
    if not settings.BRAVE_SEARCH_API_KEY:
        raise ProviderUnavailable("BRAVE_SEARCH_API_KEY is not set")
    response = requests.get(
        "https://api.search.brave.com/res/v1/web/search",
        params={"q": query, "count": min(num_results, 20), "offset": page - 1},
        headers={"X-Subscription-Token": settings.BRAVE_SEARCH_API_KEY, "Accept": "application/json"},
        timeout=settings.SEARCH_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    items = (response.json().get("web") or {}).get("results", [])
    return [_result(r.get("title"), r.get("url"), r.get("description")) for r in items]


PROVIDERS: dict[str, Provider] = {
    "searxng": _searxng,
    "ddgs": _ddgs,
    "tavily": _tavily,
    "brave": _brave,
}


class SearchChain:
    def __init__(self, providers: Optional[dict[str, Provider]] = None):
        self.providers = providers or PROVIDERS
        self._cooldown_until: dict[str, float] = {}
        self._cache: OrderedDict[tuple[str, int, int], tuple[float, list[SearchResult]]] = OrderedDict()
        self._lock = threading.Lock()

    def _cached(self, key: tuple[str, int, int]) -> Optional[list[SearchResult]]:
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > time.monotonic():
                self._cache.move_to_end(key)
                return hit[1]
        return None

    def _store(self, key: tuple[str, int, int], results: list[SearchResult]) -> None:
        with self._lock:
            self._cache[key] = (time.monotonic() + get_settings().SEARCH_CACHE_TTL_SECONDS, results)
            while len(self._cache) > CACHE_SIZE:
                self._cache.popitem(last=False)

    def search(self, query: str, num_results: int = 10, page: int = 1) -> tuple[list[SearchResult], Optional[str]]:
        """Results from the first provider that has any, and an error message
        when every provider failed (``None`` if the query simply has no hits)."""
        key = (query, num_results, page)
        cached = self._cached(key)
        if cached is not None:
            return cached, None

        settings = get_settings()
        errors: list[str] = []
        for name in settings.SEARCH_PROVIDERS:
            provider = self.providers.get(name)
            if provider is None or self._cooldown_until.get(name, 0) > time.monotonic():
                continue
            try:
                results = provider(query, num_results, page)
            except ProviderUnavailable:
                continue
            except Exception as exc:  # network errors, blocks, rate limits
                message = str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__
                logger.warning("[Search] %s failed, trying the next provider: %s", name, message)
                errors.append(f"{name}: {message}")
                self._cooldown_until[name] = time.monotonic() + settings.SEARCH_PROVIDER_COOLDOWN_SECONDS
                continue
            count_call(USAGE_KIND.get(name, "free_searches"))
            results = [r for r in results if r["link"].startswith("http")][:num_results]
            if results:
                logger.info("[Search] %s query=%r returned=%d", name, query, len(results))
                self._store(key, results)
                return results, None
            # No hits here: another engine indexes differently, so try it too.
        if errors:
            return [], "; ".join(errors)
        self._store(key, [])
        return [], None


_chain = SearchChain()


def search(query: str, num_results: int = 10, page: int = 1) -> tuple[list[SearchResult], Optional[str]]:
    return _chain.search(query, num_results, page)
