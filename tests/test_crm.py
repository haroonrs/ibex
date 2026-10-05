from __future__ import annotations

import httpx
import pytest

from zohoexport._zoho.config import ZohoSettings
from zohoexport._zoho.crm import CRMAPI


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