"""Per-run usage accounting: LLM tokens, API calls and an estimated cost.

A ``RunUsage`` is created for each sourcing run and made current with
``track_usage``. API calls (web searches, directory pages, Google Places) are counted where they
happen via ``count_call``; agent runs add their token metrics via ``add_tokens``.
Counting is thread-safe because enrichment batches run in parallel.

Costs are estimates from the list prices in settings, not billing data.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
import threading
from typing import Any, Iterator, Optional

from ibex_api.modules.lead_finder.config.settings import get_settings

# API calls counted per run, with the setting holding each one's unit price
# (None = free: SearXNG/DDGS searches, Yellow Pages and OpenStreetMap pages).
CALL_PRICES: dict[str, Optional[str]] = {
    "free_searches": None,
    "directory_pages": None,
    "google_places_requests": "GOOGLE_PLACES_COST_PER_REQUEST",
    "tavily_searches": "TAVILY_COST_PER_SEARCH",
    "brave_searches": "BRAVE_COST_PER_SEARCH",
}


@dataclass
class RunUsage:
    model: Optional[str] = None
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    llm_runs: int = 0
    calls: dict[str, int] = field(default_factory=lambda: dict.fromkeys(CALL_PRICES, 0))
    # Per-run caps on paid calls, set from the run's own options. They can only
    # lower the server's limit (see ``effective_limit``), never raise it.
    limits: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add_tokens(self, model: Optional[str], metrics: Any) -> None:
        """Add an agent run's token metrics (Agno ``RunMetrics``)."""
        with self._lock:
            self.model = self.model or model
            self.llm_runs += 1
            if metrics is None:
                return
            self.input_tokens += int(getattr(metrics, "input_tokens", 0) or 0)
            self.cached_input_tokens += int(getattr(metrics, "cache_read_tokens", 0) or 0)
            self.output_tokens += int(getattr(metrics, "output_tokens", 0) or 0)

    def count(self, kind: str, n: int = 1) -> None:
        with self._lock:
            self.calls[kind] = self.calls.get(kind, 0) + n

    def reserve(self, kind: str, limit: int) -> bool:
        """Count one ``kind`` call unless the run already used ``limit`` of them.
        Atomic, so parallel workers can't overshoot a spending cap."""
        with self._lock:
            if self.calls.get(kind, 0) >= limit:
                return False
            self.calls[kind] = self.calls.get(kind, 0) + 1
            return True

    def release(self, kind: str) -> None:
        """Give back one reserved ``kind`` call (the request failed and is not billed)."""
        with self._lock:
            self.calls[kind] = max(0, self.calls.get(kind, 0) - 1)

    def snapshot(self) -> dict[str, Any]:
        """JSON-ready totals with estimated costs in USD."""
        settings = get_settings()
        with self._lock:
            prices = settings.LLM_PRICES_PER_MILLION.get(self.model or "", {})
            uncached = max(self.input_tokens - self.cached_input_tokens, 0)
            llm_cost = (
                uncached * prices.get("input", 0)
                + self.cached_input_tokens * prices.get("cached_input", prices.get("input", 0))
                + self.output_tokens * prices.get("output", 0)
            ) / 1_000_000
            calls = dict(self.calls)
            api_cost = sum(calls.get(kind, 0) * getattr(settings, price) for kind, price in CALL_PRICES.items() if price)
            return {
                "model": self.model,
                "llm_priced": bool(prices),
                "llm_runs": self.llm_runs,
                "input_tokens": self.input_tokens,
                "cached_input_tokens": self.cached_input_tokens,
                "output_tokens": self.output_tokens,
                "total_tokens": self.input_tokens + self.output_tokens,
                **calls,
                "llm_cost_usd": round(llm_cost, 4),
                "api_cost_usd": round(api_cost, 4),
                "total_cost_usd": round(llm_cost + api_cost, 4),
            }


_current: ContextVar[Optional[RunUsage]] = ContextVar("run_usage", default=None)


@contextmanager
def track_usage(usage: Optional[RunUsage]) -> Iterator[Optional[RunUsage]]:
    """Make ``usage`` the current run's tracker for this thread/context."""
    token = _current.set(usage)
    try:
        yield usage
    finally:
        _current.reset(token)


def current_usage() -> Optional[RunUsage]:
    return _current.get()


def count_call(kind: str, n: int = 1) -> None:
    """Count a paid API call against the current run, if one is tracked."""
    usage = _current.get()
    if usage is not None:
        usage.count(kind, n)


def release_call(kind: str) -> None:
    """Undo ``reserve_call`` for a request that failed."""
    usage = _current.get()
    if usage is not None:
        usage.release(kind)


def effective_limit(kind: str, server_limit: int) -> int:
    """The cap on ``kind`` calls for the current run: the run's own limit when it
    asked for a lower one, otherwise the server's."""
    usage = _current.get()
    run_limit = usage.limits.get(kind) if usage is not None else None
    return min(server_limit, run_limit) if run_limit else server_limit


def reserve_call(kind: str, limit: int) -> bool:
    """Count a paid call against the current run, or refuse it when the run's
    ``limit`` is used up. Outside a tracked run there is nothing to cap."""
    usage = _current.get()
    return True if usage is None else usage.reserve(kind, limit)


def submit_in_context(executor: Any, fn: Any, *args: Any) -> Any:
    """``executor.submit`` that carries the current run's tracker into the
    worker thread (thread pools don't inherit context variables)."""
    return executor.submit(copy_context().run, fn, *args)
