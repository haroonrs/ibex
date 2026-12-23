import json

import httpx
import pytest
from fastapi.testclient import TestClient

from ibex_api.modules.crm_bitrix import api

from .test_leads import make_client


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    monkeypatch.setenv("BITRIX_ENV_FILE", str(env))
    monkeypatch.delenv("EXPORT_API_KEY", raising=False)
    return env


@pytest.fixture
def sent_filters():
    """Run the API against a mocked Bitrix and collect the crm.item.list filters it sends."""
    filters = []

    def handler(request):
        filters.append(json.loads(request.content)["filter"])
        return httpx.Response(200, json={"result": {"items": []}})

    api.app.dependency_overrides[api.get_client] = lambda: make_client(handler)
    yield filters
    api.app.dependency_overrides.clear()


def test_uses_env_defaults(env_file, sent_filters):
    env_file.write_text("BITRIX_FORM_NAME=Contact us\nBITRIX_DATE_FROM=2026-09-01\nBITRIX_DATE_TO=2026-09-30\n")

    r = TestClient(api.app).get("/getBitrixLeads")

    assert r.status_code == 200
    # BITRIX_FORM_NAME is no longer applied: all leads in the range are returned
    assert sent_filters[0] == {
        ">=createdTime": "2026-09-01T00:00:00",
        "<createdTime": "2026-10-01T00:00:00",
        ">id": 0,
    }


def test_query_params_override_env(env_file, sent_filters):
    env_file.write_text("BITRIX_FORM_NAME=Contact us\nBITRIX_DATE_FROM=2026-09-01\nBITRIX_DATE_TO=2026-09-30\n")

    TestClient(api.app).get("/getBitrixLeads", params={"date_to": "2026-09-10"})

    assert sent_filters[0][">=createdTime"] == "2026-09-01T00:00:00"  # still from .env
    assert sent_filters[0]["<createdTime"] == "2026-09-11T00:00:00"


def test_single_date_ignores_env_range(env_file, sent_filters):
    env_file.write_text("BITRIX_DATE_FROM=2026-09-01\nBITRIX_DATE_TO=2026-09-30\n")

    TestClient(api.app).get("/getBitrixLeads", params={"date": "2026-09-15"})

    assert sent_filters[0][">=createdTime"] == "2026-09-15T00:00:00"
    assert sent_filters[0]["<createdTime"] == "2026-09-16T00:00:00"


def test_empty_env_values_mean_no_filter(env_file, sent_filters):
    env_file.write_text("BITRIX_FORM_NAME=\nBITRIX_DATE_FROM=\nBITRIX_DATE_TO=\n")

    TestClient(api.app).get("/getBitrixLeads")

    assert sent_filters[0] == {">id": 0}


def test_invalid_env_date(env_file, sent_filters):
    env_file.write_text("BITRIX_DATE_FROM=01/09/2026\n")

    r = TestClient(api.app).get("/getBitrixLeads")

    assert r.status_code == 500
    assert "BITRIX_DATE_FROM must be YYYY-MM-DD" in r.json()["detail"]


def test_reversed_range_rejected(env_file, sent_filters):
    env_file.write_text("BITRIX_DATE_FROM=2026-09-30\nBITRIX_DATE_TO=2026-09-01\n")

    assert TestClient(api.app).get("/getBitrixLeads").status_code == 422


def test_forms_endpoint(env_file):
    from .test_leads import FORMS

    api.app.dependency_overrides[api.get_client] = lambda: make_client(lambda r: None, forms=FORMS)
    try:
        r = TestClient(api.app).get("/forms")
    finally:
        api.app.dependency_overrides.clear()

    assert r.status_code == 200
    assert r.json() == {"count": 2, "items": [
        {"id": 9, "name": "Contact", "active": True, "is_callback": False},
        {"id": 25, "name": "Newsletters Form", "active": True, "is_callback": False},
    ]}


def test_form_params_are_not_filters(env_file, sent_filters):
    r = TestClient(api.app).get("/getBitrixLeads", params={"form_id": 9, "form_name": "Contact",
                                                  "date_from": "2026-09-01", "date_to": "2026-09-30"})

    assert r.status_code == 200
    assert "categories" in r.json()
    assert sent_filters[0] == {
        ">=createdTime": "2026-09-01T00:00:00",
        "<createdTime": "2026-10-01T00:00:00",
        ">id": 0,
    }


def test_api_key_required_when_configured(env_file, sent_filters, monkeypatch):
    monkeypatch.setenv("EXPORT_API_KEY", "k")
    client = TestClient(api.app)

    assert client.get("/forms").status_code == 401
    assert client.get("/getBitrixLeads").status_code == 401
    assert client.get("/getBitrixLeads", headers={"X-API-Key": "k"}).status_code == 200


def test_old_leads_path_removed(env_file, sent_filters):
    assert TestClient(api.app).get("/leads").status_code == 404
