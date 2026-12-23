from __future__ import annotations

import httpx
import pytest

from zohoexport._zoho.config import ZohoSettings
from zohoexport._zoho.crm import CRMAPI
from zohoexport._zoho.client import ZohoCampaignsClient


class FakeTokens:
    def get_access_token(self):
        return "access-token"

    def invalidate(self):
        pass


def test_crm_api_upserts_records_and_preserves_partial_results():
    def respond(request):
        assert request.url == "https://www.zohoapis.com/crm/v8/Leads/upsert"
        assert request.headers["Authorization"] == "Zoho-oauthtoken access-token"
        assert request.read() == (
            b'{"data":[{"Last_Name":"Lovelace"},{"Last_Name":"Bad"}],"duplicate_check_fields":["Email"]}'
        )
        return httpx.Response(
            207,
            json={
                "data": [
                    {"status": "success", "code": "SUCCESS", "action": "update", "details": {"id": "1001"}},
                    {"status": "error", "code": "INVALID_DATA", "message": "Rejected"},
                ]
            },
        )

    settings = ZohoSettings(access_token="access-token", _env_file=None)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        api = CRMAPI(settings, FakeTokens(), client)
        results = api.upsert_records(
            "Leads", [{"Last_Name": "Lovelace"}, {"Last_Name": "Bad"}], duplicate_check_fields=["Email"]
        )

    assert results == [
        {"status": "success", "code": "SUCCESS", "message": None, "action": "update", "id": "1001"},
        {"status": "failed", "code": "INVALID_DATA", "message": "Rejected", "error": "Rejected"},
    ]


def test_crm_api_rejects_batches_over_100_before_request():
    settings = ZohoSettings(access_token="access-token", _env_file=None)
    with httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("unexpected request"))) as client:
        api = CRMAPI(settings, FakeTokens(), client)
        with pytest.raises(ValueError, match="at most 100"):
            api.upsert_records("Leads", [{"Last_Name": "Lead"}] * 101, duplicate_check_fields=["Email"])


def test_crm_api_forwards_get_parameters_and_upsert_response():
    calls = []

    def respond(request):
        calls.append(request)
        if request.method == "GET":
            assert str(request.url) == "https://www.zohoapis.com/crm/v8/Leads?fields=Last_Name%2CEmail"
            return httpx.Response(200, json={"data": [{"Last_Name": "Lovelace", "Email": "ada@example.com"}]})
        assert request.url == "https://www.zohoapis.com/crm/v8/Leads/upsert"
        assert request.read() == b'{"data":[{"Last_Name":"Lovelace","Email":"ada@example.com"}]}'
        return httpx.Response(200, json={"data": [{"code": "SUCCESS", "status": "success"}]})

    settings = ZohoSettings(access_token="access-token", _env_file=None)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        api = CRMAPI(settings, FakeTokens(), client)
        leads = api.get_records("Leads", fields="Last_Name,Email")
        upserted = api.upsert("Leads", {"data": [{"Last_Name": "Lovelace", "Email": "ada@example.com"}]})

    assert leads == {"data": [{"Last_Name": "Lovelace", "Email": "ada@example.com"}]}
    assert upserted == {"data": [{"code": "SUCCESS", "status": "success"}]}
    assert len(calls) == 2


def test_crm_api_refreshes_access_token_after_unauthorized_response():
    token_requests = 0
    crm_requests = 0

    def respond(request):
        nonlocal token_requests, crm_requests
        if request.url == "https://accounts.zoho.com/oauth/v2/token":
            token_requests += 1
            assert b"grant_type=refresh_token" in request.content
            assert b"client_id=client-id" in request.content
            assert b"client_secret=client-secret" in request.content
            assert b"refresh_token=refresh-token" in request.content
            return httpx.Response(200, json={"access_token": f"token-{token_requests}", "expires_in": 3600})

        crm_requests += 1
        if crm_requests == 1:
            assert request.headers["Authorization"] == "Zoho-oauthtoken token-1"
            return httpx.Response(401, json={"code": "INVALID_TOKEN"})
        assert request.headers["Authorization"] == "Zoho-oauthtoken token-2"
        return httpx.Response(200, json={"data": []})

    settings = ZohoSettings(
        client_id="client-id",
        client_secret="client-secret",
        refresh_token="refresh-token",
        _env_file=None,
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        zoho = ZohoCampaignsClient(settings, http_client=client)
        result = zoho.crm.get_records("Leads", fields="Last_Name,Email")

    assert result == {"data": []}
    assert token_requests == 2


def test_crm_api_search_paging_limits_and_empty_204():
    urls = []

    def respond(request):
        urls.append(str(request.url))
        if request.url.path == "/crm/v8/Leads/search":
            return httpx.Response(204)
        return httpx.Response(200, json={"data": [{"id": "1"}], "info": {"more_records": False}})

    settings = ZohoSettings(access_token="access-token", _env_file=None)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        api = CRMAPI(settings, FakeTokens(), client)
        api.get_records("Leads", fields="Email", page=2, per_page=200, page_token="TOKEN")
        empty = api.search_records(
            "Leads", criteria="(Created_Time:greater_equal:2026-10-01T00:00:00+00:00)", fields="Email", per_page=200
        )
        with pytest.raises(ValueError, match="between 1 and 200"):
            api.search_records("Leads", criteria="(Email:equals:a@b.c)", fields="Email", per_page=201)

    assert empty == {"data": [], "info": {"count": 0, "more_records": False}}
    assert len(urls) == 2
    assert urls[0] == "https://www.zohoapis.com/crm/v8/Leads?fields=Email&page=2&per_page=200&page_token=TOKEN"
    assert urls[1].startswith("https://www.zohoapis.com/crm/v8/Leads/search?criteria=")
