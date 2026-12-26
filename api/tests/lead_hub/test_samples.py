"""Keep the JSON files in samples/ in step with the API."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.lead_hub.conftest import FakeDatabase

SAMPLES = Path(__file__).resolve().parents[2] / "ibex_api" / "modules" / "lead_hub" / "samples"

VIEW_COLUMNS = [
    "source_code", "lead_id", "email", "first_name", "last_name", "phone", "company",
    "job_title", "city", "country", "zoho_sync_status", "zoho_contact_id", "ingested_at",
]


def load(name: str) -> Any:
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


# Rows the fake database hands back, in order: the lead_source lookup first, then
# the ids from each INSERT ... RETURNING (None = company already exists, so the
# next row answers the follow-up lookup).
@pytest.mark.parametrize(
    ("path", "sample", "db_rows"),
    [
        ("/webScrapingLeads", "web-scraping-leads", [(1,), (501,), (1001,)]),
        (
            "/webScrapingLeads",
            "web-scraping-leads.bulk",
            [(1,), (501,), None, (501,), (1001,), (1002,), (1003,)],
        ),
        ("/bitrixLeads", "bitrix-leads", [(2,), (2001,)]),
        ("/bitrixLeads", "bitrix-leads.bulk", [(2,), (2001,), (2002,), (2003,)]),
        ("/zoomWebinarLeads", "zoom-webinar-leads", [(3,), (301,), (3001,), (3002,)]),
        (
            "/zoomWebinarLeads",
            "zoom-webinar-leads.bulk",
            [(3,), (301,), (3001,), (302,), (3002,), (3003,)],
        ),
        ("/fileUploadLeads", "file-upload-leads", [(4,), (401,), (4001,), (4002,)]),
        ("/apolloLeads", "apollo-leads", [(6,), (6001,)]),
        ("/apolloLeads", "apollo-leads.bulk", [(6,), (6001,), (6002,)]),
    ],
)
def test_post_samples_match_responses(
    db: FakeDatabase, client: TestClient, path: str, sample: str, db_rows: list[Any]
) -> None:
    db.fetchone_results = db_rows

    response = client.post(path, json=load(f"{sample}.request.json"))

    assert response.status_code == 201
    assert response.json() == load(f"{sample}.response.json")


def test_get_leads_sample_matches_view(db: FakeDatabase, client: TestClient) -> None:
    rows = load("get-leads.response.json")
    assert all(list(row) == VIEW_COLUMNS for row in rows)
    db.fetchall_result = [(row,) for row in rows]

    response = client.get("/leads", params={"from": "2026-10-01", "to": "2026-10-03"})

    assert response.status_code == 200
    assert response.json() == rows


def _bitrix(lead_id: Any) -> dict[str, Any]:
    return {"id": lead_id, "createdTime": "2026-10-01T09:15:42+03:00"}


def _webinar(registrants: list[dict[str, Any]]) -> dict[str, Any]:
    return {"webinar": {"id": 1}, "registrants": registrants}


ERROR_REQUESTS = {
    "get_leads_missing_date": ("get", "/leads", {"from": "2026-10-01"}),
    "get_leads_reversed_range": ("get", "/leads", {"from": "2026-10-03", "to": "2026-10-01"}),
    "web_scraping_invalid_lead_type": ("post", "/webScrapingLeads", {"lead_type": "robot"}),
    "bitrix_missing_created_time": ("post", "/bitrixLeads", {"id": 48213}),
    "bitrix_bulk_record_invalid": ("post", "/bitrixLeads", [_bitrix(1), _bitrix("abc")]),
    "zoom_registrant_missing_email": ("post", "/zoomWebinarLeads", _webinar([{"id": "r1"}])),
    "zoom_bulk_registrant_missing_email": (
        "post",
        "/zoomWebinarLeads",
        [_webinar([{"id": "r1", "email": "a@example.com"}]), _webinar([{"id": "r2"}])],
    ),
    "bulk_empty_array": ("post", "/bitrixLeads", []),
    "bulk_too_many_records": ("post", "/bitrixLeads", [_bitrix(i) for i in range(1001)]),
    "file_upload_record_missing_email": (
        "post",
        "/fileUploadLeads",
        {"records": [{"email": "a@example.com"}, {"first_name": "No email"}]},
    ),
    "apollo_bulk_record_missing_email": (
        "post",
        "/apolloLeads",
        [{"email": "a@example.com"}, {"first_name": "No email"}],
    ),
    "apollo_invalid_origin": ("post", "/apolloLeads", {"email": "x@example.com", "origin": "linkedin"}),
}


def test_every_error_sample_is_exercised() -> None:
    assert set(load("error-responses.json")) == set(ERROR_REQUESTS)


@pytest.mark.parametrize("name", sorted(ERROR_REQUESTS))
def test_error_samples_match_responses(db: FakeDatabase, client: TestClient, name: str) -> None:
    expected = load("error-responses.json")[name]
    method, path, data = ERROR_REQUESTS[name]

    if method == "get":
        response = client.get(path, params=data)
    else:
        response = client.post(path, json=data)

    assert response.status_code == expected["status"]
    assert response.json() == expected["body"]
