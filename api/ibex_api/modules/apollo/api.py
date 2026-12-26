"""Apollo.io module: find people in Apollo or load saved contacts, then send the
ones a person approves to the Lead Hub.

Searching, lists and saved contacts are free. Revealing emails for searched
people (``/people/enrich``) spends Apollo credits: about 1 per person, capped
per request by APOLLO_MAX_ENRICH_PER_REQUEST. Nothing is sent to the Lead Hub
until ``/export-to-lead-hub`` is called with leads a person has ticked.
"""

from __future__ import annotations

import math
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator

from . import records
from .client import (
    BULK_MATCH_SIZE,
    MAX_PAGE,
    MAX_PER_PAGE,
    ApolloClient,
    ApolloError,
    ApolloNotConfigured,
    ApolloSettings,
)
from .leadhub import LeadHubError, lead_hub_url, send_to_lead_hub

SENIORITIES = (
    "owner", "founder", "c_suite", "partner", "vp", "head", "director", "manager",
    "senior", "entry", "intern",
)
DEFAULT_MAX_ENRICH = 50

app = FastAPI(title="Apollo.io module")

_client: ApolloClient | None = None
_client_lock = threading.Lock()


def get_client() -> ApolloClient:
    global _client
    with _client_lock:
        if _client is None:
            try:
                _client = ApolloClient(ApolloSettings.from_env())
            except ApolloNotConfigured as e:
                raise HTTPException(503, str(e))
        return _client


def max_enrich() -> int:
    return int(os.environ.get("APOLLO_MAX_ENRICH_PER_REQUEST") or DEFAULT_MAX_ENRICH)


@contextmanager
def apollo_errors() -> Iterator[None]:
    try:
        yield
    except ApolloError as e:
        raise HTTPException(e.status, str(e))


def _clean_list(values: list[str]) -> list[str]:
    return [v.strip() for v in values if v and v.strip()]


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "configured": bool((os.environ.get("APOLLO_API_KEY") or "").strip())}


@app.get("/config")
def config() -> dict[str, Any]:
    """What the page needs to build its form and warn about credits."""
    return {
        "seniorities": list(SENIORITIES),
        "max_enrich_per_request": max_enrich(),
        "max_per_page": MAX_PER_PAGE,
        "configured": bool((os.environ.get("APOLLO_API_KEY") or "").strip()),
        "lead_hub_configured": lead_hub_url() is not None,
    }


class PeopleSearchRequest(BaseModel):
    titles: list[str] = []
    seniorities: list[str] = []
    person_locations: list[str] = []
    organization_locations: list[str] = []
    employee_ranges: list[str] = Field(default=[], description='Company sizes as "min,max", e.g. "11,50"')
    domains: list[str] = Field(default=[], description="Company domains, without www.")
    keywords: str | None = None
    page: int = Field(default=1, ge=1, le=MAX_PAGE)
    per_page: int = Field(default=25, ge=1, le=MAX_PER_PAGE)

    @field_validator("seniorities")
    @classmethod
    def _known_seniorities(cls, values: list[str]) -> list[str]:
        unknown = sorted(set(values) - set(SENIORITIES))
        if unknown:
            raise ValueError(f"unknown seniorities {unknown}; choose from {list(SENIORITIES)}")
        return values

    @field_validator("employee_ranges")
    @classmethod
    def _ranges(cls, values: list[str]) -> list[str]:
        for value in values:
            low, _, high = value.partition(",")
            if not (low.strip().isdigit() and high.strip().isdigit()):
                raise ValueError(f'employee range {value!r} must look like "11,50"')
        return values


@app.post("/people/search")
def search_people(
    body: PeopleSearchRequest, client: Annotated[ApolloClient, Depends(get_client)]
) -> dict[str, Any]:
    """Search Apollo's database for people. Free: returns no emails, and last
    names may be obscured until the person is enriched."""
    filters = {
        "person_titles": _clean_list(body.titles),
        "person_seniorities": body.seniorities,
        "person_locations": _clean_list(body.person_locations),
        "organization_locations": _clean_list(body.organization_locations),
        "organization_num_employees_ranges": [r.replace(" ", "") for r in body.employee_ranges],
        "q_organization_domains_list": [
            d.lower().removeprefix("www.") for d in _clean_list(body.domains)
        ],
        "q_keywords": (body.keywords or "").strip() or None,
    }
    if not any(filters.values()):
        raise HTTPException(422, "Add at least one filter before searching Apollo")
    with apollo_errors():
        result = client.search_people(filters, body.page, body.per_page)
    total = int(result.get("total_entries") or 0)
    people = [records.search_result(p) for p in result.get("people") or [] if isinstance(p, dict)]
    return {
        "people": people,
        "page": body.page,
        "per_page": body.per_page,
        "total_entries": total,
        "total_pages": min(math.ceil(total / body.per_page), MAX_PAGE),
    }


class EnrichRequest(BaseModel):
    person_ids: list[str] = Field(min_length=1, description="apollo_person_id values from a search")


@app.post("/people/enrich")
def enrich_people(
    body: EnrichRequest, client: Annotated[ApolloClient, Depends(get_client)]
) -> dict[str, Any]:
    """Reveal work emails for the given people. SPENDS APOLLO CREDITS (about 1
    each, none for a person Apollo can't match). Returns the leads, the ids Apollo
    could not match, and the credits Apollo reports. If Apollo fails part-way,
    the people already enriched (and paid for) are returned with ``error`` set."""
    ids = list(dict.fromkeys(i.strip() for i in body.person_ids if i.strip()))
    limit = max_enrich()
    if len(ids) > limit:
        raise HTTPException(
            422, f"At most {limit} people can be enriched at once (APOLLO_MAX_ENRICH_PER_REQUEST)"
        )
    items: list[dict[str, Any]] = []
    not_found: list[str] = []
    credits = 0.0
    error: str | None = None
    for start in range(0, len(ids), BULK_MATCH_SIZE):
        batch = ids[start:start + BULK_MATCH_SIZE]
        try:
            result = client.bulk_match(batch)
        except ApolloError as e:
            if not items and not not_found:
                raise HTTPException(e.status, str(e))
            error = f"{e} ({len(ids) - start} people were not enriched)"
            break
        credits += float(result.get("credits_consumed") or 0)
        matches = result.get("matches") or []
        for index, person_id in enumerate(batch):
            match = matches[index] if index < len(matches) else None
            if isinstance(match, dict):
                items.append(records.lead(match, "search"))
            else:
                not_found.append(person_id)
    return {"items": items, "not_found": not_found, "credits_consumed": credits, "error": error}


@app.get("/lists")
def contact_lists(client: Annotated[ApolloClient, Depends(get_client)]) -> dict[str, Any]:
    """The account's contact lists: ``items`` of ``{id, name, count}``, by name."""
    with apollo_errors():
        labels = client.contact_lists()
    items = [
        {"id": label.get("id"), "name": label.get("name") or "", "count": label.get("cached_count")}
        for label in labels
        if isinstance(label, dict) and label.get("modality") == "contacts" and label.get("id")
    ]
    return {"items": sorted(items, key=lambda item: item["name"].lower())}


class ContactsSearchRequest(BaseModel):
    list_ids: list[str] = []
    keywords: str | None = None
    page: int = Field(default=1, ge=1, le=MAX_PAGE)
    per_page: int = Field(default=50, ge=1, le=MAX_PER_PAGE)


@app.post("/contacts/search")
def search_contacts(
    body: ContactsSearchRequest, client: Annotated[ApolloClient, Depends(get_client)]
) -> dict[str, Any]:
    """Contacts already saved in the Apollo account, newest changes first. Free."""
    with apollo_errors():
        result = client.search_contacts(
            _clean_list(body.list_ids), (body.keywords or "").strip() or None, body.page, body.per_page
        )
        names = {
            label.get("id"): label.get("name")
            for label in client.contact_lists()
            if isinstance(label, dict)
        }
    pagination = result.get("pagination") or {}
    contacts = []
    for contact in result.get("contacts") or []:
        if isinstance(contact, dict):
            lists = [names[i] for i in contact.get("label_ids") or [] if names.get(i)]
            contacts.append(records.lead(contact, "saved_contact", lists))
    return {
        "items": contacts,
        "page": int(pagination.get("page") or body.page),
        "per_page": int(pagination.get("per_page") or body.per_page),
        "total_entries": int(pagination.get("total_entries") or len(contacts)),
        "total_pages": min(int(pagination.get("total_pages") or 1), MAX_PAGE),
    }


class ExportToLeadHubRequest(BaseModel):
    leads: list[dict[str, Any]] = Field(
        min_length=1, description="Leads as /people/enrich or /contacts/search return them"
    )


@app.post("/export-to-lead-hub")
def export_to_lead_hub(body: ExportToLeadHubRequest) -> dict[str, Any]:
    """Send leads a person has reviewed to the Lead Hub (its ``POST /apolloLeads``).
    Every lead needs an email. Returns ``{sent, items: [{lead_id, email}, ...]}``."""
    missing = [i for i, lead in enumerate(body.leads) if not str(lead.get("email") or "").strip()]
    if missing:
        raise HTTPException(422, f"Leads without an email can't go to the Lead Hub (rows {missing[:10]})")
    if not lead_hub_url():
        raise HTTPException(503, "LEAD_HUB_API_URL is not configured on the API")
    try:
        items = send_to_lead_hub(body.leads)
    except LeadHubError as e:
        raise HTTPException(502, str(e))
    return {"sent": len(items), "items": items}

