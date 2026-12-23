"""Label each lead with where it came from: web form name, inbound/outbound call, AI call, ...

The label is derived from the lead's own fields, in this order:

1. ``webformId`` set → the web form's name (category_type ``web_form``);
2. source ``AI CALLING`` → "AI call";
3. source ``CALL`` → "Inbound call" / "Outbound call" from the title Bitrix telephony writes
   ("<number> - Incoming call" / "… Outgoing call"), else "Call" when the direction isn't
   recorded (e.g. leads imported from call campaigns). The "Call routed to: …" description
   appears on both directions, so it isn't used;
4. otherwise the source's name from the portal's source directory ("Website", "E-Mail", ...).
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from .client import BitrixClient
from .forms import list_forms

# Lead fields categorize() reads; added to the select when the caller narrows it.
CATEGORY_FIELDS = ["title", "sourceId", "sourceDescription", "webformId"]

_AI_CALL_SOURCES = {"AI CALLING"}


def lead_sources(client: BitrixClient) -> dict[str, str]:
    """Source id → display name from the portal's SOURCE directory."""
    body = client.call("crm.status.list", {"filter": {"ENTITY_ID": "SOURCE"}})
    return {str(s["STATUS_ID"]): " ".join(str(s["NAME"]).split()) for s in body.get("result") or []}


def categorize(
    lead: dict[str, Any],
    sources: dict[str, str],
    form_names: dict[int, str],
) -> tuple[str, str]:
    """Return ``(category, category_type)`` for one lead."""
    form_id = int(lead.get("webformId") or 0)
    if form_id:
        return form_names.get(form_id, f"Web form #{form_id}"), "web_form"

    source = str(lead.get("sourceId") or "")
    if source.upper() in _AI_CALL_SOURCES or sources.get(source, "").upper() in _AI_CALL_SOURCES:
        return "AI call", "ai_call"
    if source == "CALL":
        title = (lead.get("title") or "").casefold()
        if "outgoing call" in title:
            return "Outbound call", "outbound_call"
        if "incoming call" in title:
            return "Inbound call", "inbound_call"
        return "Call", "call"
    if source == "WEBFORM":
        return "CRM form", "web_form"
    if not source:
        return "Unknown", "unknown"
    return sources.get(source, source), "source"


def add_categories(client: BitrixClient, items: list[dict[str, Any]]) -> dict[str, int]:
    """Set ``category`` and ``category_type`` on each lead in place; return counts per category."""
    sources = lead_sources(client)
    form_names = {f["id"]: f["name"] for f in list_forms(client, include_inactive=True, include_callback=True)}
    counts: Counter[str] = Counter()
    for item in items:
        item["category"], item["category_type"] = categorize(item, sources, form_names)
        counts[item["category"]] += 1
    return dict(counts.most_common())
