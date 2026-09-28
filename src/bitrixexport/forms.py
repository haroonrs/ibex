"""CRM web forms (crm.webform.list), used to populate a form picker and resolve names to ids."""

from __future__ import annotations

from typing import Any

from .client import BitrixClient


def _normalize(name: str) -> str:
    # Form names can carry trailing spaces / non-breaking spaces, e.g. "Newsletters Form\xa0".
    return " ".join(name.split()).casefold()


def list_forms(
    client: BitrixClient,
    *,
    include_inactive: bool = False,
    include_callback: bool = False,
) -> list[dict[str, Any]]:
    """Return CRM web forms as ``{"id", "name", "active", "is_callback"}``, sorted by name.

    ``crm.webform.list`` isn't in the new REST docs but is available on the portal.
    Callback forms (auto-created per phone number) are excluded unless asked for.
    """
    forms: list[dict[str, Any]] = []
    start: int | None = 0
    while start is not None:
        body = client.call("crm.webform.list", {"start": start})
        for raw in body.get("result") or []:
            form = {
                "id": int(raw["ID"]),
                "name": " ".join(str(raw.get("NAME") or "").split()),
                "active": raw.get("ACTIVE") == "Y",
                "is_callback": raw.get("IS_CALLBACK_FORM") == "Y",
            }
            if (form["active"] or include_inactive) and (not form["is_callback"] or include_callback):
                forms.append(form)
        start = body.get("next")
    return sorted(forms, key=lambda f: f["name"].casefold())


def find_form(client: BitrixClient, name: str) -> dict[str, Any] | None:
    """Find a form by name (case- and whitespace-insensitive), including inactive/callback forms."""
    wanted = _normalize(name)
    for form in list_forms(client, include_inactive=True, include_callback=True):
        if _normalize(form["name"]) == wanted:
            return form
    return None
