from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from ibex_api.modules.apollo import api, leadhub
from ibex_api.modules.apollo.client import ApolloClient, ApolloSettings


class FakeApollo:
    """Records each request and answers from ``routes`` keyed by path."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, Any] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.routes[request.url.path.removeprefix("/api/v1/")]
        if callable(answer):
            answer = answer(request)
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)

    def calls(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(path)]


@pytest.fixture
def apollo() -> FakeApollo:
    return FakeApollo()


@pytest.fixture
def client(apollo: FakeApollo, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APOLLO_API_KEY", "test-key")
    fake = ApolloClient(
        ApolloSettings(api_key="test-key"), http=httpx.Client(transport=httpx.MockTransport(apollo.handler))
    )
    api.app.dependency_overrides[api.get_client] = lambda: fake
    yield TestClient(api.app)
    api.app.dependency_overrides.clear()


def _person(i: int, **extra: Any) -> dict[str, Any]:
    return {
        "id": f"p{i}", "first_name": f"First{i}", "last_name_obfuscated": "Le***e",
        "title": "Owner", "has_email": True, "has_city": True,
        "organization": {"name": f"Company {i}"}, **extra,
    }


def _match(person_id: str) -> dict[str, Any]:
    return {
        "id": person_id, "first_name": "Marcus", "last_name": "Lee", "title": "Owner",
        "email": f"{person_id}@example.com", "email_status": "verified", "seniority": "owner",
        "city": "Plano", "state": "Texas", "country": "United States",
        "organization": {"name": "Brightline Dental", "primary_domain": "brightline-dental.com", "industry": "dental"},
    }


# ---- people search -------------------------------------------------------

def test_search_sends_filters_as_query_arrays_with_the_api_key(client, apollo):
    apollo.routes["mixed_people/api_search"] = {"total_entries": 230, "people": [_person(1)]}

    response = client.post("/people/search", json={
        "titles": ["Owner", " CPA "], "seniorities": ["owner"], "person_locations": ["Dallas, Texas"],
        "employee_ranges": ["11, 50"], "domains": ["www.Example.com"], "per_page": 25, "page": 2,
    })

    assert response.status_code == 200
    request = apollo.requests[0]
    assert request.method == "POST"
    assert request.headers["x-api-key"] == "test-key"
    params = request.url.params
    assert params.get_list("person_titles[]") == ["Owner", "CPA"]
    assert params.get_list("person_seniorities[]") == ["owner"]
    assert params.get_list("organization_num_employees_ranges[]") == ["11,50"]
    assert params.get_list("q_organization_domains_list[]") == ["example.com"]
    assert (params["page"], params["per_page"]) == ("2", "25")
    assert "q_keywords" not in params
    body = response.json()
    assert body["total_pages"] == 10
    assert body["people"] == [{
        "apollo_person_id": "p1", "first_name": "First1", "last_name": "Le***e", "job_title": "Owner",
        "company_name": "Company 1", "has_email": True, "has_location": True,
    }]


def test_search_without_filters_is_refused(client, apollo):
    response = client.post("/people/search", json={"titles": ["  "]})
    assert response.status_code == 422
    assert apollo.requests == []


def test_unknown_seniority_is_refused(client):
    assert client.post("/people/search", json={"seniorities": ["boss"]}).status_code == 422


def test_rate_limit_is_passed_on_with_the_wait(client, apollo):
    apollo.routes["mixed_people/api_search"] = httpx.Response(
        429, headers={"retry-after": "42"},
        json={"error_details": {"code": "USAGE.RATE_LIMIT.API_RATE_LIMIT_EXCEEDED", "message": "Too many requests"}},
    )
    response = client.post("/people/search", json={"titles": ["Owner"]})
    assert response.status_code == 429
    assert "42 seconds" in response.json()["detail"]


def test_missing_api_key_answers_503(monkeypatch):
    monkeypatch.delenv("APOLLO_API_KEY", raising=False)
    monkeypatch.setattr(api, "_client", None)
    response = TestClient(api.app).post("/people/search", json={"titles": ["Owner"]})
    assert response.status_code == 503
    assert "APOLLO_API_KEY" in response.json()["detail"]


# ---- enrichment (spends credits) ------------------------------------------

def test_enrich_batches_by_ten_and_reports_misses_and_credits(client, apollo):
    def bulk(request: httpx.Request) -> dict[str, Any]:
        ids = [d["id"] for d in json.loads(request.content)["details"]]
        return {"credits_consumed": float(len(ids)), "matches": [None if i == "p3" else _match(i) for i in ids]}
    apollo.routes["people/bulk_match"] = bulk

    response = client.post("/people/enrich", json={"person_ids": [f"p{i}" for i in range(25)] + ["p1"]})

    assert response.status_code == 200
    calls = apollo.calls("people/bulk_match")
    assert [len(json.loads(c.content)["details"]) for c in calls] == [10, 10, 5]
    assert calls[0].url.params["reveal_personal_emails"] == "false"
    assert calls[0].url.params["reveal_phone_number"] == "false"
    body = response.json()
    assert body["not_found"] == ["p3"]
    assert body["credits_consumed"] == 25.0
    assert body["error"] is None
    assert len(body["items"]) == 24
    lead = body["items"][0]
    assert lead["origin"] == "search"
    assert (lead["apollo_person_id"], lead["email"], lead["company_domain"]) == ("p0", "p0@example.com", "brightline-dental.com")
    assert lead["location"] == "Plano, Texas, United States"


def test_enrich_over_the_cap_spends_nothing(client, apollo, monkeypatch):
    monkeypatch.setenv("APOLLO_MAX_ENRICH_PER_REQUEST", "5")
    response = client.post("/people/enrich", json={"person_ids": [f"p{i}" for i in range(6)]})
    assert response.status_code == 422
    assert apollo.requests == []


def test_enrich_failure_after_a_paid_batch_keeps_what_was_paid_for(client, apollo):
    def bulk(request: httpx.Request) -> Any:
        ids = [d["id"] for d in json.loads(request.content)["details"]]
        if "p10" in ids:
            return httpx.Response(500, json={"error": "boom"})
        return {"credits_consumed": 10, "matches": [_match(i) for i in ids]}
    apollo.routes["people/bulk_match"] = bulk

    body = client.post("/people/enrich", json={"person_ids": [f"p{i}" for i in range(15)]}).json()

    assert len(body["items"]) == 10
    assert "5 people were not enriched" in body["error"]


# ---- saved contacts -------------------------------------------------------

LABELS = [
    {"id": "L1", "name": "Dallas CPA firms", "modality": "contacts", "cached_count": 12},
    {"id": "L2", "name": "Accounts list", "modality": "accounts", "cached_count": 3},
    {"id": "L0", "name": "aaa early", "modality": "contacts", "cached_count": 1},
]


def test_lists_are_contact_lists_only_sorted_by_name(client, apollo):
    apollo.routes["labels"] = LABELS
    assert client.get("/lists").json() == {"items": [
        {"id": "L0", "name": "aaa early", "count": 1},
        {"id": "L1", "name": "Dallas CPA firms", "count": 12},
    ]}


def test_contacts_search_maps_contacts_with_phone_and_list_names(client, apollo):
    apollo.routes["labels"] = LABELS
    apollo.routes["contacts/search"] = {
        "pagination": {"page": 1, "per_page": 50, "total_entries": 1, "total_pages": 1},
        "contacts": [{
            "id": "c1", "person_id": "p9", "first_name": "Priya", "last_name": "Raman",
            "email": "priya@northwind-cpa.com", "email_status": "verified", "title": "Managing Partner",
            "organization_name": "Northwind CPA Group", "label_ids": ["L1"],
            "phone_numbers": [{"raw_number": "(214) 555-0147", "sanitized_number": "+12145550147"}],
            "present_raw_address": "Dallas, Texas, United States",
        }],
    }

    response = client.post("/contacts/search", json={"list_ids": ["L1"], "keywords": "cpa"})

    sent = json.loads(apollo.calls("contacts/search")[0].content)
    assert sent["contact_label_ids"] == ["L1"]
    assert sent["q_keywords"] == "cpa"
    lead = response.json()["items"][0]
    assert lead["origin"] == "saved_contact"
    assert (lead["apollo_contact_id"], lead["apollo_person_id"]) == ("c1", "p9")
    assert lead["phone"] == "+12145550147"
    assert lead["apollo_lists"] == ["Dallas CPA firms"]
    assert lead["location"] == "Dallas, Texas, United States"


# ---- export to the Lead Hub -----------------------------------------------

def test_export_refuses_leads_without_email(client):
    response = client.post("/export-to-lead-hub", json={"leads": [{"email": "a@example.com"}, {"email": " "}]})
    assert response.status_code == 422
    assert "[1]" in response.json()["detail"]


def test_export_needs_the_lead_hub_url(client, monkeypatch):
    monkeypatch.delenv("LEAD_HUB_API_URL", raising=False)
    response = client.post("/export-to-lead-hub", json={"leads": [{"email": "a@example.com"}]})
    assert response.status_code == 503


def test_send_to_lead_hub_posts_batches_to_apollo_leads(monkeypatch):
    monkeypatch.setenv("LEAD_HUB_API_URL", "http://hub.test/hub/")
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://hub.test/hub/apolloLeads"
        batch = json.loads(request.content)
        seen.append(len(batch))
        return httpx.Response(201, json=[{"lead_id": i, "email": r["email"]} for i, r in enumerate(batch)])

    leads = [{"email": f"u{i}@example.com"} for i in range(1001)]
    results = leadhub.send_to_lead_hub(leads, http=httpx.Client(transport=httpx.MockTransport(handler)))

    assert seen == [1000, 1]
    assert len(results) == 1001
