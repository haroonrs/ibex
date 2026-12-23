import json

import httpx
import pytest
from fastapi.testclient import TestClient

from ibex_api.modules.crm_bitrix import api, leadhub

LEAD = {
    "id": 33021,
    "title": "+1 555 010 0101 - Incoming call",
    "name": "",
    "lastName": "",
    "stageId": "NEW",
    "sourceId": "CALL",
    "sourceDescription": "",
    "webformId": 0,
    "isManualOpportunity": "N",
    "createdTime": "2026-09-26T16:05:12+03:00",
    "email": "",
    "phone": "+15550100101",
    "contact": {"email": "sam@example.com", "first_name": "Sam", "last_name": "Lee", "phone": None},
    "category": "Inbound call",
    "category_type": "inbound_call",
}


def hub(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def hub_url(monkeypatch):
    monkeypatch.setenv("LEAD_HUB_API_URL", "http://hub.example/")
    monkeypatch.delenv("EXPORT_API_KEY", raising=False)


def test_hub_lead_falls_back_to_contact_and_nulls_blanks():
    record = leadhub.hub_lead(LEAD)

    assert (record["name"], record["lastName"]) == ("Sam", "Lee")
    assert record["email"] == "sam@example.com"
    assert record["phone"] == "+15550100101"
    assert record["sourceDescription"] is None
    # Everything else is passed through for the Lead Hub's raw_payload.
    assert record["id"] == 33021 and record["category_type"] == "inbound_call"
    assert record["contact"] == LEAD["contact"]


def test_send_posts_one_bulk_request(hub_url):
    sent = []

    def handler(request):
        sent.append((str(request.url), json.loads(request.content)))
        return httpx.Response(201, json=[{"lead_id": 1, "bitrix_lead_id": 33021}])

    assert leadhub.send_to_lead_hub([LEAD], http=hub(handler)) == [{"lead_id": 1, "bitrix_lead_id": 33021}]
    url, body = sent[0]
    assert url == "http://hub.example/bitrixLeads"
    assert isinstance(body, list) and body[0]["email"] == "sam@example.com"


def test_send_raises_with_hub_detail(hub_url):
    handler = lambda request: httpx.Response(422, json={"detail": "[0]: Missing required field: createdTime"})

    with pytest.raises(leadhub.LeadHubError, match=r"HTTP 422: \[0\]: Missing required field: createdTime"):
        leadhub.send_to_lead_hub([LEAD], http=hub(handler))


def test_endpoint_sends_leads(hub_url, monkeypatch):
    monkeypatch.setattr(api, "send_to_lead_hub", lambda leads: [{"lead_id": 1, "bitrix_lead_id": leads[0]["id"]}])

    r = TestClient(api.app).post("/exportToLeadHub", json={"leads": [LEAD]})

    assert r.status_code == 200
    assert r.json() == {"sent": 1, "items": [{"lead_id": 1, "bitrix_lead_id": 33021}]}


def test_endpoint_without_hub_url_is_503(monkeypatch):
    monkeypatch.delenv("LEAD_HUB_API_URL", raising=False)
    monkeypatch.delenv("EXPORT_API_KEY", raising=False)

    assert TestClient(api.app).post("/exportToLeadHub", json={"leads": [LEAD]}).status_code == 503


def test_endpoint_hub_rejection_is_502(hub_url, monkeypatch):
    def fail(leads):
        raise leadhub.LeadHubError("Lead Hub rejected leads 1-1 (0 already saved): HTTP 500: boom")

    monkeypatch.setattr(api, "send_to_lead_hub", fail)

    r = TestClient(api.app).post("/exportToLeadHub", json={"leads": [LEAD]})

    assert r.status_code == 502
    assert "HTTP 500: boom" in r.json()["detail"]


def test_endpoint_rejects_empty_list(hub_url):
    assert TestClient(api.app).post("/exportToLeadHub", json={"leads": []}).status_code == 422


def test_endpoint_requires_api_key(hub_url, monkeypatch):
    monkeypatch.setenv("EXPORT_API_KEY", "secret")

    assert TestClient(api.app).post("/exportToLeadHub", json={"leads": [LEAD]}).status_code == 401
