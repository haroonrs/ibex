import json

import httpx
import pytest

from ibex_api.modules.crm_bitrix import BitrixAuthError, BitrixClient, BitrixError, BitrixOAuth, build_lead_filter, export_leads
from ibex_api.modules.crm_bitrix.config import persist_refresh_token

OAUTH_URL = "https://oauth.bitrix.info/oauth/token/"
REST_BASE = "https://example.bitrix24.com/rest/"


def token_response(n: int = 1) -> httpx.Response:
    return httpx.Response(200, json={
        "access_token": f"access-{n}",
        "refresh_token": f"refresh-{n}",
        "expires_in": 3600,
        "client_endpoint": REST_BASE,
    })


def items_response(items: list[dict]) -> httpx.Response:
    return httpx.Response(200, json={"result": {"items": items}, "total": len(items)})


def body_of(request: httpx.Request) -> dict:
    return json.loads(request.content)


FORMS = [
    {"ID": "9", "NAME": "Contact", "ACTIVE": "Y", "IS_CALLBACK_FORM": "N"},
    {"ID": "25", "NAME": "Newsletters Form\xa0", "ACTIVE": "Y", "IS_CALLBACK_FORM": "N"},
    {"ID": "7", "NAME": "Old Survey", "ACTIVE": "N", "IS_CALLBACK_FORM": "N"},
    {"ID": "3", "NAME": 'Callback from "14253954318" of February 18', "ACTIVE": "Y", "IS_CALLBACK_FORM": "Y"},
]


SOURCES = [
    {"STATUS_ID": "CALL", "NAME": "Call"},
    {"STATUS_ID": "WEB", "NAME": "Website"},
    {"STATUS_ID": "EMAIL", "NAME": "E-Mail"},
    {"STATUS_ID": "2", "NAME": "AI CALLING"},
]


def make_client(rest_handler, refreshed=None, forms=(), sources=SOURCES) -> BitrixClient:
    """Client whose OAuth server issues access-1, access-2, ... on each refresh.

    crm.webform.list answers with ``forms`` and crm.status.list with ``sources``; every other
    REST call goes to ``rest_handler``.
    """
    issued = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal issued
        if str(request.url).startswith(OAUTH_URL):
            issued += 1
            return token_response(issued)
        if request.url.path.endswith("/crm.webform.list"):
            return httpx.Response(200, json={"result": list(forms)})
        if request.url.path.endswith("/crm.status.list"):
            return httpx.Response(200, json={"result": list(sources)})
        return rest_handler(request)

    transport = httpx.MockTransport(handler)
    auth = BitrixOAuth("cid", "secret", "refresh-0", on_refresh=refreshed,
                       http=httpx.Client(transport=transport))
    return BitrixClient(auth, transport=transport)


def test_filter_single_day_is_inclusive():
    flt = build_lead_filter(form_name="Contact us", date_from="2026-09-01", date_to="2026-09-01")
    assert flt == {
        "%title": "Contact us",
        ">=createdTime": "2026-09-01T00:00:00",
        "<createdTime": "2026-09-02T00:00:00",
    }


def test_filter_exact_match_on_source_description():
    flt = build_lead_filter(form_name="Quote", form_field="sourceDescription", match="exact")
    assert flt == {"=sourceDescription": "Quote"}


def test_token_refresh_is_get_with_env_credentials():
    seen = []

    def handler(request):
        seen.append(request)
        return token_response()

    auth = BitrixOAuth("cid", "secret", "r0", http=httpx.Client(transport=httpx.MockTransport(handler)))
    auth.get_tokens()

    assert seen[0].method == "GET"
    assert str(seen[0].url).startswith(OAUTH_URL)
    assert dict(seen[0].url.params) == {
        "grant_type": "refresh_token", "client_id": "cid", "client_secret": "secret", "refresh_token": "r0",
    }


def test_crm_item_list_request_shape():
    requests = []

    def handler(request):
        requests.append(request)
        return items_response([])

    export_leads(make_client(handler), form_name="Contact us", date_from="2026-09-01", date_to="2026-09-30")

    request = requests[0]
    assert request.method == "POST"
    assert str(request.url) == REST_BASE + "crm.item.list"
    body = body_of(request)
    assert body["auth"] == "access-1"
    assert body["entityTypeId"] == 1
    assert body["filter"] == {
        "%title": "Contact us",
        ">=createdTime": "2026-09-01T00:00:00",
        "<createdTime": "2026-10-01T00:00:00",
        ">id": 0,
    }
    assert body["order"] == {"id": "ASC"}
    assert "title" in body["select"] and "createdTime" in body["select"]


def test_export_paginates_by_id_and_reuses_token():
    requests = []

    def handler(request):
        body = body_of(request)
        assert body["auth"] == "access-1"
        requests.append(body)
        start_id = body["filter"][">id"]
        count = 50 if start_id == 0 else 3
        return items_response([{"id": start_id + i + 1, "title": "Contact us"} for i in range(count)])

    result = export_leads(make_client(handler), form_name="Contact us", date="2026-09-01")

    assert result["count"] == 53
    assert [r["filter"][">id"] for r in requests] == [0, 50]


def test_custom_select_always_includes_id():
    bodies = []

    def handler(request):
        bodies.append(body_of(request))
        return items_response([])

    export_leads(make_client(handler), select=["title"])
    # id for pagination; sourceId/sourceDescription/webformId for the category
    assert bodies[0]["select"] == ["id", "title", "sourceId", "sourceDescription", "webformId"]


def test_expired_token_triggers_refresh_and_retry():
    seen, refreshed = [], []

    def handler(request):
        token = body_of(request)["auth"]
        seen.append(token)
        if token == "access-1":
            return httpx.Response(401, json={"error": "expired_token"})
        return items_response([{"id": 1}])

    result = export_leads(make_client(handler, refreshed=refreshed.append))
    assert result["count"] == 1
    assert seen == ["access-1", "access-2"]
    assert [t.refresh_token for t in refreshed] == ["refresh-1", "refresh-2"]


def test_invalid_refresh_token_raises_auth_error():
    transport = httpx.MockTransport(
        lambda r: httpx.Response(400, json={"error": "invalid_grant", "error_description": "bad"})
    )
    auth = BitrixOAuth("cid", "secret", "stale", http=httpx.Client(transport=transport))
    with pytest.raises(BitrixAuthError, match=OAUTH_URL) as exc:
        export_leads(BitrixClient(auth, transport=transport))
    assert exc.value.code == "invalid_grant"


def test_missing_credentials():
    with pytest.raises(ValueError, match="client_secret, refresh_token"):
        BitrixOAuth("cid", "", "")


def test_persist_refresh_token_rewrites_env(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("BITRIX_CLIENT_ID=cid\nBITRIX_REFRESH_TOKEN=old\n")
    monkeypatch.setenv("BITRIX_ENV_FILE", str(env))

    auth = BitrixOAuth("cid", "secret", "old", on_refresh=persist_refresh_token,
                       http=httpx.Client(transport=httpx.MockTransport(lambda r: token_response(7))))
    auth.get_tokens()

    assert env.read_text() == "BITRIX_CLIENT_ID=cid\nBITRIX_REFRESH_TOKEN=refresh-7\n"


def test_configured_client_endpoint_used_for_rest_calls():
    rest_urls = []

    def handler(request):
        if str(request.url).startswith(OAUTH_URL):
            return httpx.Response(200, json={"access_token": "a", "refresh_token": "r", "expires_in": 3600})
        rest_urls.append(str(request.url))
        if request.url.path.endswith("/crm.item.list"):
            return items_response([])
        return httpx.Response(200, json={"result": []})

    transport = httpx.MockTransport(handler)
    auth = BitrixOAuth("cid", "secret", "r0", client_endpoint="https://agfintax.bitrix24.in/rest/",
                       http=httpx.Client(transport=transport))
    export_leads(BitrixClient(auth, transport=transport))

    assert rest_urls[0] == "https://agfintax.bitrix24.in/rest/crm.item.list"
    assert all(u.startswith("https://agfintax.bitrix24.in/rest/") for u in rest_urls)


def test_limit_stops_early():
    def handler(request):
        return items_response([{"id": i} for i in range(1, 51)])

    assert export_leads(make_client(handler), limit=5)["count"] == 5


def test_bitrix_error_raised():
    def handler(request):
        return httpx.Response(403, json={"error": "ACCESS_DENIED", "error_description": "no crm scope"})

    with pytest.raises(BitrixError) as exc:
        export_leads(make_client(handler))
    assert exc.value.code == "ACCESS_DENIED"


def test_rate_limit_is_retried(monkeypatch):
    monkeypatch.setattr("ibex_api.modules.crm_bitrix.client.time.sleep", lambda s: None)
    calls = iter([
        httpx.Response(503, json={"error": "QUERY_LIMIT_EXCEEDED"}),
        items_response([{"id": 1}]),
    ])

    result = export_leads(make_client(lambda r: next(calls)))
    assert result["count"] == 1


def test_list_forms_hides_inactive_and_callback_and_cleans_names():
    from ibex_api.modules.crm_bitrix import list_forms

    forms = list_forms(make_client(lambda r: None, forms=FORMS))
    assert forms == [
        {"id": 9, "name": "Contact", "active": True, "is_callback": False},
        {"id": 25, "name": "Newsletters Form", "active": True, "is_callback": False},
    ]
    assert len(list_forms(make_client(lambda r: None, forms=FORMS),
                          include_inactive=True, include_callback=True)) == 4


def test_form_id_filters_on_webform_id():
    bodies = []

    def handler(request):
        bodies.append(body_of(request))
        return items_response([])

    result = export_leads(make_client(handler, forms=FORMS), form_id=9, date="2026-09-01")
    assert bodies[0]["filter"]["webformId"] == 9
    assert not any(k.endswith("title") for k in bodies[0]["filter"])
    assert result["form"] == {"id": 9}


def test_known_form_name_resolves_to_id():
    bodies = []

    def handler(request):
        bodies.append(body_of(request))
        return items_response([])

    result = export_leads(make_client(handler, forms=FORMS), form_name="  newsletters form ")
    assert bodies[0]["filter"] == {"webformId": 25, ">id": 0}
    assert result["form"] == {"id": 25, "name": "Newsletters Form"}


def test_unknown_form_name_falls_back_to_title_match():
    bodies = []

    def handler(request):
        bodies.append(body_of(request))
        return items_response([])

    result = export_leads(make_client(handler, forms=FORMS), form_name="Tax Filing Request")
    assert bodies[0]["filter"] == {"%title": "Tax Filing Request", ">id": 0}
    assert result["form"] is None


class FakeSecrets:
    def __init__(self, values):
        self.string = json.dumps(values)

    def get_secret_value(self, SecretId):
        return {"SecretString": self.string}

    def put_secret_value(self, SecretId, SecretString):
        self.string = SecretString


def test_refresh_token_read_from_and_saved_to_secret(tmp_path, monkeypatch):
    from ibex_api.modules.crm_bitrix import config

    env = tmp_path / ".env"
    env.write_text("BITRIX_REFRESH_TOKEN=stale\n")
    secrets = FakeSecrets({"BITRIX_CLIENT_SECRET": "s", "BITRIX_REFRESH_TOKEN": "current"})
    monkeypatch.setattr(config, "_secrets_client", lambda: secrets)
    monkeypatch.setenv("BITRIX_ENV_FILE", str(env))
    monkeypatch.setenv("BITRIX_TOKEN_SECRET_ID", "bitrix-secret")
    monkeypatch.setenv("BITRIX_CLIENT_ID", "cid")
    monkeypatch.setenv("BITRIX_CLIENT_SECRET", "s")

    auth = config.oauth_from_env()
    assert auth.refresh_token == "current"

    auth._http = httpx.Client(transport=httpx.MockTransport(lambda r: token_response(7)))
    auth.get_tokens()

    assert json.loads(secrets.string) == {"BITRIX_CLIENT_SECRET": "s", "BITRIX_REFRESH_TOKEN": "refresh-7"}
    assert env.read_text() == "BITRIX_REFRESH_TOKEN=stale\n"  # .env untouched


def test_categories():
    from ibex_api.modules.crm_bitrix.categories import categorize

    sources = {s["STATUS_ID"]: s["NAME"] for s in SOURCES}
    forms = {9: "Contact"}
    cases = [
        ({"webformId": 9, "sourceId": "WEBFORM", "title": 'Complete CRM form "Contact"'}, ("Contact", "web_form")),
        ({"webformId": 9, "sourceId": "CALL", "title": "Prashanth"}, ("Contact", "web_form")),
        ({"webformId": 77, "sourceId": "WEBFORM"}, ("Web form #77", "web_form")),
        ({"sourceId": "WEBFORM"}, ("CRM form", "web_form")),
        ({"sourceId": "CALL", "title": "+1 425 395 4318 - Incoming call"}, ("Inbound call", "inbound_call")),
        ({"sourceId": "CALL", "title": "Ram", "sourceDescription": "Call routed to: 14253954318."},
         ("Call", "call")),  # "Call routed to" is on outgoing calls too
        ({"sourceId": "CALL", "title": "+1 425 395 4318 - Outgoing call"}, ("Outbound call", "outbound_call")),
        ({"sourceId": "CALL", "title": "Ravi", "sourceDescription": "Tax filing webinar"}, ("Call", "call")),
        ({"sourceId": "AI CALLING", "title": "+1 206 - Missed Call"}, ("AI call", "ai_call")),
        ({"sourceId": "2"}, ("AI call", "ai_call")),
        ({"sourceId": "WEB"}, ("Website", "source")),
        ({"sourceId": "EMAIL"}, ("E-Mail", "source")),
        ({"sourceId": "RC_GENERATOR"}, ("RC_GENERATOR", "source")),
        ({"sourceId": None}, ("Unknown", "unknown")),
    ]
    for lead, expected in cases:
        assert categorize(lead, sources, forms) == expected, lead


def test_export_adds_category_and_counts():
    def handler(request):
        return items_response([
            {"id": 1, "webformId": 9, "sourceId": "WEBFORM", "title": "x"},
            {"id": 2, "webformId": 0, "sourceId": "CALL", "title": "1 - Outgoing call"},
            {"id": 3, "webformId": 0, "sourceId": "CALL", "title": "2 - Outgoing call"},
            {"id": 4, "webformId": 0, "sourceId": "WEB", "title": "y"},
        ])

    result = export_leads(make_client(handler, forms=FORMS), date="2026-09-01")

    assert [(i["category"], i["category_type"]) for i in result["items"]] == [
        ("Contact", "web_form"), ("Outbound call", "outbound_call"),
        ("Outbound call", "outbound_call"), ("Website", "source"),
    ]
    assert result["categories"] == {"Outbound call": 2, "Contact": 1, "Website": 1}
