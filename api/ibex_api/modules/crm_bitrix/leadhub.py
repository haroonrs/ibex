"""Send reviewed Bitrix leads to the Lead Hub REST API (``leadhubexport``).

The Lead Hub owns the database; this service only calls its ``POST /bitrixLeads``.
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


def _clean(value: Any) -> Any:
    """Bitrix sends "" for unset text fields; the Lead Hub should store NULL."""
    return value.strip() or None if isinstance(value, str) else value


def hub_lead(lead: dict[str, Any]) -> dict[str, Any]:
    """One ``POST /bitrixLeads`` record for a lead as ``/getBitrixLeads`` returns it.

    The lead's own fields are kept (the Lead Hub stores the whole body as ``raw_payload``);
    names, email and phone fall back to the linked contact (``contact_details=true``).
    """
    contact = lead.get("contact") or {}
    return {
        **lead,
        "name": _clean(lead.get("name")) or _clean(contact.get("first_name")),
        "lastName": _clean(lead.get("lastName")) or _clean(contact.get("last_name")),
        "email": _clean(lead.get("email")) or _clean(contact.get("email")),
        "phone": _clean(lead.get("phone")) or _clean(contact.get("phone")),
        "sourceDescription": _clean(lead.get("sourceDescription")),
    }


def _error_detail(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return f"HTTP {response.status_code}: {detail or response.text[:300] or response.reason_phrase}"


def send_to_lead_hub(leads: list[dict[str, Any]], *, http: httpx.Client | None = None) -> list[dict[str, Any]]:
    """POST the leads to the Lead Hub; returns its ``[{lead_id, bitrix_lead_id}, ...]``."""
    url = lead_hub_url()
    if not url:
        raise LeadHubError("LEAD_HUB_API_URL is not configured")
    timeout = float(os.environ.get("LEAD_HUB_TIMEOUT_SECONDS") or 60)
    records = [hub_lead(lead) for lead in leads]
    results: list[dict[str, Any]] = []
    with http or httpx.Client(timeout=timeout) as client:
        for start in range(0, len(records), MAX_BATCH_SIZE):
            batch = records[start:start + MAX_BATCH_SIZE]
            try:
                response = client.post(f"{url}/bitrixLeads", json=batch)
            except httpx.HTTPError as e:
                raise LeadHubError(f"Lead Hub unreachable ({len(results)} already saved): {e}") from e
            if response.status_code != 201:
                raise LeadHubError(
                    f"Lead Hub rejected leads {start + 1}-{start + len(batch)} "
                    f"({len(results)} already saved): {_error_detail(response)}"
                )
            results.extend(response.json())
    return results
