"""Resolve each lead's email, name and phone for exporting it elsewhere (e.g. Zoho).

Web forms store these in different places, so each value is taken from the first place
that has it:

1. the lead's standard fields (``name``, ``lastName``, ``email``, ``phone``);
2. lead custom fields whose label is exactly "Email", "First Name", "Name", "Contact", ...
   (e.g. the Newsletters form), found by label so no field ids are hard-coded;
3. the CRM contact linked by ``contactId`` (e.g. the Contact form, which only links one).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .client import BitrixClient

CONTACT_ENTITY_TYPE_ID = 3
LEAD_ENTITY_TYPE_ID = 1

# Custom-field labels (whitespace/case-insensitive, exact) that hold each value.
# Exact labels keep look-alikes such as "Shareholder 1 Email" out.
_LABELS = {
    "email": {"email", "email address", "e-mail"},
    "first_name": {"first name"},
    "last_name": {"last name"},
    "full_name": {"name", "full name"},
    "phone": {"phone", "phone number", "contact", "contact number", "mobile"},
}

# Standard lead fields needed on top of the caller's select. ``email``/``phone`` are the first
# multifield values; ``fm`` itself is only returned for ``select: ["*"]``.
_BASE_FIELDS = ["name", "lastName", "email", "phone", "contactId"]


def _normalize(label: str) -> str:
    return " ".join(label.split()).casefold()


def _text(value: Any) -> str | None:
    if isinstance(value, list):
        value = next((v for v in value if v), None)
    text = str(value).strip() if value is not None else ""
    return text or None


def _multifield(item: dict[str, Any], type_id: str) -> str | None:
    if value := _text(item.get(type_id.lower())):
        return value
    return next((_text(f.get("value")) for f in item.get("fm") or [] if f.get("typeId") == type_id
                 and _text(f.get("value"))), None)


def _split_name(full: str | None) -> tuple[str | None, str | None]:
    if not full:
        return None, None
    first, _, last = full.rpartition(" ")
    return (first, last) if first else (None, last)


def lead_custom_fields(client: BitrixClient) -> dict[str, list[str]]:
    """Map each value kind (email, first_name, ...) to lead custom-field ids with a matching label."""
    fields = client.call("crm.item.fields", {"entityTypeId": LEAD_ENTITY_TYPE_ID})["result"]["fields"]
    found: dict[str, list[str]] = {kind: [] for kind in _LABELS}
    for field_id, meta in fields.items():
        if not field_id.startswith("uf") or meta.get("type") != "string":
            continue
        label = _normalize(str(meta.get("title") or ""))
        for kind, labels in _LABELS.items():
            if label in labels:
                found[kind].append(field_id)
    return found


def contact_select(custom_fields: dict[str, list[str]]) -> list[str]:
    """Lead fields to request so ``add_contact_details`` can resolve every value."""
    return _BASE_FIELDS + [f for ids in custom_fields.values() for f in ids]


def _linked_contacts(client: BitrixClient, ids: Iterable[int]) -> dict[int, dict[str, Any]]:
    ids = sorted(set(ids))
    contacts: dict[int, dict[str, Any]] = {}
    for start in range(0, len(ids), 50):
        batch = ids[start:start + 50]
        for contact in client.list_items(CONTACT_ENTITY_TYPE_ID, filter={"@id": batch},
                                         select=["id", "name", "lastName", "email", "phone"]):
            contacts[int(contact["id"])] = contact
    return contacts


def add_contact_details(
    client: BitrixClient,
    items: list[dict[str, Any]],
    custom_fields: dict[str, list[str]],
) -> None:
    """Add ``contact: {email, first_name, last_name, phone}`` to each lead, in place.

    With no last name, the full name is split on its last space ("Kiran Nagaraja"); a single
    word becomes the last name, which Zoho CRM requires. Missing values are None.
    """

    def custom(item: dict[str, Any], kind: str) -> str | None:
        return next((v for f in custom_fields.get(kind, []) if (v := _text(item.get(f)))), None)

    for item in items:
        first = _text(item.get("name")) or custom(item, "first_name")
        last = _text(item.get("lastName")) or custom(item, "last_name")
        if not last:
            first, last = _split_name(first or custom(item, "full_name"))
        item["contact"] = {
            "email": _multifield(item, "EMAIL") or custom(item, "email"),
            "first_name": first,
            "last_name": last,
            "phone": _multifield(item, "PHONE") or custom(item, "phone"),
        }

    missing = [i for i in items if not i["contact"]["email"] or not i["contact"]["last_name"]]
    linked = _linked_contacts(client, (int(i["contactId"]) for i in missing if i.get("contactId")))
    for item in missing:
        contact = linked.get(int(item.get("contactId") or 0))
        if not contact:
            continue
        details = item["contact"]
        if not details["last_name"]:
            details["first_name"] = _text(contact.get("name"))
            details["last_name"] = _text(contact.get("lastName"))
            if not details["last_name"]:
                details["first_name"], details["last_name"] = _split_name(details["first_name"])
        details["email"] = details["email"] or _multifield(contact, "EMAIL")
        details["phone"] = details["phone"] or _multifield(contact, "PHONE")
