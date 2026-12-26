"""Send reviewed Apollo leads to the Lead Hub's ``POST /apolloLeads``.

The Lead Hub owns the database; this module only calls its API.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

# The Lead Hub rejects requests with more records than this (HTTP 413).
MAX_BATCH_SIZE = 1000


class LeadHubError(Exception):
    """The Lead Hub is not configured, unreachable, or rejected the leads."""


def lead_hub_url() -> str | None:
    return (os.environ.get("LEAD_HUB_API_URL") or "").strip().rstrip("/") or None


def _error_detail(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return f"HTTP {response.status_code}: {detail or response.text[:300] or response.reason_phrase}"


def send_to_lead_hub(leads: list[dict[str, Any]], *, http: httpx.Client | None = None) -> list[dict[str, Any]]:
    """POST the leads to the Lead Hub; returns its ``[{lead_id, email}, ...]``."""
    url = lead_hub_url()
    if not url:
        raise LeadHubError("LEAD_HUB_API_URL is not configured")
    timeout = float(os.environ.get("LEAD_HUB_TIMEOUT_SECONDS") or 60)
    results: list[dict[str, Any]] = []
    with http or httpx.Client(timeout=timeout) as client:
        for start in range(0, len(leads), MAX_BATCH_SIZE):
            batch = leads[start:start + MAX_BATCH_SIZE]
            try:
                response = client.post(f"{url}/apolloLeads", json=batch)
            except httpx.HTTPError as e:
                raise LeadHubError(f"Lead Hub unreachable ({len(results)} already saved): {e}") from e
            if response.status_code != 201:
                raise LeadHubError(
                    f"Lead Hub rejected leads {start + 1}-{start + len(batch)} "
                    f"({len(results)} already saved): {_error_detail(response)}"
                )
            results.extend(response.json())
    return results
