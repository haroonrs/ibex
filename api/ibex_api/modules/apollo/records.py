"""Turn Apollo's person and contact objects into the shapes the page and the Lead Hub use."""

from __future__ import annotations

from typing import Any


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _org(record: dict[str, Any]) -> dict[str, Any]:
    org = record.get("organization")
    return org if isinstance(org, dict) else {}


def _location(record: dict[str, Any]) -> str | None:
    parts = [_text(record.get(k)) for k in ("city", "state", "country")]
    joined = ", ".join(p for p in parts if p)
    return joined or _text(record.get("present_raw_address"))


def search_result(person: dict[str, Any]) -> dict[str, Any]:
    """One row of a people search. No email yet; the last name may be obscured."""
    org = _org(person)
    return {
        "apollo_person_id": _text(person.get("id")),
        "first_name": _text(person.get("first_name")),
        "last_name": _text(person.get("last_name")) or _text(person.get("last_name_obfuscated")),
        "job_title": _text(person.get("title")),
        "company_name": _text(org.get("name")),
        "has_email": bool(person.get("has_email")),
        "has_location": bool(person.get("has_city") or person.get("has_state") or person.get("has_country")),
    }


def _first_phone(record: dict[str, Any]) -> str | None:
    numbers = record.get("phone_numbers")
    if not isinstance(numbers, list):
        contact = record.get("contact")
        numbers = contact.get("phone_numbers") if isinstance(contact, dict) else None
    for number in numbers or []:
        if isinstance(number, dict):
            value = _text(number.get("sanitized_number")) or _text(number.get("raw_number"))
            if value:
                return value
    return _text(record.get("sanitized_phone"))


def lead(record: dict[str, Any], origin: str, list_names: list[str] | None = None) -> dict[str, Any]:
    """A Lead Hub ``/apolloLeads`` record from an enriched person (``origin="search"``)
    or a saved contact (``origin="saved_contact"``). ``apollo`` keeps Apollo's own object."""
    org = _org(record)
    is_contact = origin == "saved_contact"
    return {
        "origin": origin,
        "apollo_person_id": _text(record.get("person_id")) if is_contact else _text(record.get("id")),
        "apollo_contact_id": _text(record.get("id")) if is_contact else None,
        "first_name": _text(record.get("first_name")),
        "last_name": _text(record.get("last_name")),
        "email": _text(record.get("email")),
        "email_status": _text(record.get("email_status")),
        "phone": _first_phone(record),
        "job_title": _text(record.get("title")),
        "seniority": _text(record.get("seniority")),
        "linkedin_url": _text(record.get("linkedin_url")),
        "company_name": _text(record.get("organization_name")) or _text(org.get("name")),
        "company_domain": _text(org.get("primary_domain")),
        "industry": _text(org.get("industry")),
        "city": _text(record.get("city")),
        "state": _text(record.get("state")),
        "country": _text(record.get("country")),
        "location": _location(record),
        "apollo_lists": list_names or [],
        "apollo": record,
    }
