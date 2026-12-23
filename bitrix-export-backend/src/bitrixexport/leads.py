"""Lead export via crm.item.list (entityTypeId 1): filter by date range, label each lead's category."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from .categories import CATEGORY_FIELDS, add_categories
from .client import BitrixClient
from .contacts import add_contact_details, contact_select, lead_custom_fields
from .forms import find_form

LEAD_ENTITY_TYPE_ID = 1

DateField = Literal["createdTime", "updatedTime", "movedTime"]
FormField = Literal["title", "sourceDescription", "sourceId"]
MatchMode = Literal["contains", "exact"]

DEFAULT_SELECT = [
    "id",
    "title",
    "name",
    "lastName",
    "stageId",
    "sourceId",
    "sourceDescription",
    "webformId",
    "assignedById",
    "opportunity",
    "isManualOpportunity",
    "createdTime",
]


def _as_datetime(value: date | datetime | str, *, end_of_day: bool = False) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value) if "T" in value else date.fromisoformat(value)
    if isinstance(value, datetime):
        return value
    return datetime.combine(value + timedelta(days=1) if end_of_day else value, time.min)


def build_lead_filter(
    *,
    form_id: int | None = None,
    form_name: str | None = None,
    form_field: FormField = "title",
    match: MatchMode = "contains",
    date_from: date | datetime | str | None = None,
    date_to: date | datetime | str | None = None,
    date_field: DateField = "createdTime",
) -> dict[str, Any]:
    """Build a ``crm.item.list`` filter.

    ``form_id`` filters exactly on the lead's ``webformId``. Otherwise ``form_name`` is
    matched as text against ``form_field`` (the title, ``Complete CRM form "<name>"``, by
    default). A bare date for ``date_to`` is inclusive of that whole day.
    Naive datetimes are interpreted by Bitrix in the portal's time zone.
    """
    flt: dict[str, Any] = {}
    if form_id is not None:
        flt["webformId"] = form_id
    elif form_name:
        flt[("%" if match == "contains" else "=") + form_field] = form_name
    if date_from is not None:
        flt[">=" + date_field] = _as_datetime(date_from).isoformat()
    if date_to is not None:
        flt["<" + date_field] = _as_datetime(date_to, end_of_day=True).isoformat()
    return flt


def export_leads(
    client: BitrixClient,
    *,
    form_id: int | None = None,
    form_name: str | None = None,
    date: date | datetime | str | None = None,
    date_from: date | datetime | str | None = None,
    date_to: date | datetime | str | None = None,
    date_field: DateField = "createdTime",
    form_field: FormField = "title",
    match: MatchMode = "contains",
    select: list[str] | None = None,
    limit: int | None = None,
    contact_details: bool = False,
) -> dict[str, Any]:
    """Fetch leads and return a JSON-serialisable export payload.

    ``date`` is shorthand for a single day (sets both date_from and date_to).
    ``select`` defaults to DEFAULT_SELECT; pass ``["*"]`` for all fields.
    A ``form_name`` equal to a CRM web form's name is resolved to its id for an exact
    match; any other name falls back to a text match on ``form_field``.
    ``contact_details`` adds ``contact: {email, first_name, last_name, phone}`` to each lead
    (see ``contacts.add_contact_details``).
    Every lead gets ``category`` / ``category_type`` (see ``categories.categorize``), and the
    payload a ``categories`` count per category.
    """
    if date is not None:
        date_from = date_to = date
    form = None
    if form_id is None and form_name:
        form = find_form(client, form_name)
        if form:
            form_id = form["id"]
    flt = build_lead_filter(
        form_id=form_id,
        form_name=form_name,
        form_field=form_field,
        match=match,
        date_from=date_from,
        date_to=date_to,
        date_field=date_field,
    )
    select = list(select or DEFAULT_SELECT)
    if "*" not in select:
        select += [f for f in CATEGORY_FIELDS if f not in select]
    if contact_details:
        custom_fields = lead_custom_fields(client)
        if "*" not in select:
            select += [f for f in contact_select(custom_fields) if f not in select]
    leads = list(client.list_items(LEAD_ENTITY_TYPE_ID, filter=flt, select=select, limit=limit))
    if contact_details:
        add_contact_details(client, leads, custom_fields)
    categories = add_categories(client, leads)
    return {
        "entity": "lead",
        "form": {"id": form["id"], "name": form["name"]} if form else ({"id": form_id} if form_id else None),
        "filter": flt,
        "count": len(leads),
        "categories": categories,
        "items": leads,
    }
