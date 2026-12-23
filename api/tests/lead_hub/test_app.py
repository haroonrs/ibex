from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

import ibex_api.modules.lead_hub.app as app_module
from tests.lead_hub.conftest import FakeDatabase


def test_get_leads_queries_view_with_dates(db: FakeDatabase, client: TestClient) -> None:
    db.fetchall_result = [({"source_code": "BITRIX24", "lead_id": 7},)]

    response = client.get("/leads", params={"from": "2026-01-01", "to": "2026-01-31"})

    assert response.status_code == 200
    assert response.json() == [{"source_code": "BITRIX24", "lead_id": 7}]
    sql, params = db.executed[0]
    assert "FROM v_campaign_contact" in sql
    assert params == (date(2026, 1, 1), date(2026, 1, 31))


def test_get_leads_rejects_reversed_range(db: FakeDatabase, client: TestClient) -> None:
    response = client.get("/leads", params={"from": "2026-02-01", "to": "2026-01-01"})

    assert response.status_code == 422
    assert db.executed == []


def test_get_leads_requires_both_dates(db: FakeDatabase, client: TestClient) -> None:
    assert client.get("/leads", params={"from": "2026-01-01"}).status_code == 422


def test_individual_web_scraping_lead_skips_company(db: FakeDatabase, client: TestClient) -> None:
    db.fetchone_results = [(1,), (42,)]

    response = client.post(
        "/webScrapingLeads",
        json={"email": "alex@example.com", "first_name": "Alex", "lead_source": "directory"},
    )

    assert response.status_code == 201
    assert response.json() == {"lead_id": 42, "company_id": None}
    assert db.statements("INSERT INTO web_scraping_company") == []
    _, params = db.statements("INSERT INTO web_scraping_lead")[0]
    assert params[:5] == (1, None, "individual", "directory", "Alex")


def test_company_web_scraping_lead_writes_company(db: FakeDatabase, client: TestClient) -> None:
    db.fetchone_results = [(1,), (9,), (42,)]

    response = client.post(
        "/webScrapingLeads",
        json={
            "lead_type": "company",
            "company_name": "Acme Inc.",
            "email": "alex@acme.example",
            "company": {"domain": "acme.example", "industry": "Technology"},
        },
    )

    assert response.status_code == 201
    assert response.json() == {"lead_id": 42, "company_id": 9}
    _, company_params = db.statements("INSERT INTO web_scraping_company")[0]
    assert company_params[0] == "Acme Inc."
    _, lead_params = db.statements("INSERT INTO web_scraping_lead")[0]
    assert lead_params[1] == 9


def test_company_web_scraping_lead_reuses_existing_company(
    db: FakeDatabase, client: TestClient
) -> None:
    db.fetchone_results = [(1,), None, (5,), (42,)]

    response = client.post(
        "/webScrapingLeads",
        json={"lead_type": "company", "company": {"domain": "acme.example"}},
    )

    assert response.status_code == 201
    assert response.json() == {"lead_id": 42, "company_id": 5}


def test_web_scraping_lead_rejects_unknown_type(db: FakeDatabase, client: TestClient) -> None:
    response = client.post("/webScrapingLeads", json={"lead_type": "robot"})

    assert response.status_code == 422
    assert db.executed == []


def test_bitrix_lead_parses_fields(db: FakeDatabase, client: TestClient) -> None:
    db.fetchone_results = [(2,), (77,)]

    response = client.post(
        "/bitrixLeads",
        json={
            "id": "123",
            "createdTime": "2026-10-01T10:00:00Z",
            "assignedById": 5,
            "stageId": "IN_PROCESS",
            "isManualOpportunity": "N",
        },
    )

    assert response.status_code == 201
    assert response.json() == {"lead_id": 77, "bitrix_lead_id": 123}
    _, params = db.statements("INSERT INTO bitrix_lead")[0]
    assert params[:5] == (
        2, 123, datetime(2026, 10, 1, 10, tzinfo=timezone.utc), 5, "IN_PROCESS"
    )
    assert params[12] is False


@pytest.mark.parametrize(
    "body",
    [
        {"createdTime": "2026-10-01T10:00:00Z"},
        {"id": "123"},
        {"id": "abc", "createdTime": "2026-10-01T10:00:00Z"},
        {"id": "123", "createdTime": "not-a-date"},
        {"id": "123", "createdTime": "2026-10-01T10:00:00Z", "isManualOpportunity": "maybe"},
    ],
)
def test_bitrix_lead_rejects_invalid_body(
    db: FakeDatabase, client: TestClient, body: dict[str, Any]
) -> None:
    assert client.post("/bitrixLeads", json=body).status_code == 422
    assert db.executed == []


def test_zoom_webinar_writes_webinar_and_registrants(db: FakeDatabase, client: TestClient) -> None:
    db.fetchone_results = [(3,), (11,), (100,), (101,)]

    response = client.post(
        "/zoomWebinarLeads",
        json={
            "webinar": {"id": 987654321, "topic": "Tax 101", "start_time": "2026-10-05T15:00:00Z"},
            "registrants": [
                {
                    "id": "r1",
                    "email": "a@example.com",
                    "create_time": "2026-10-01T09:00:00Z",
                    "custom_questions": [{"title": "Role", "value": "CFO"}],
                },
                {"id": "r2", "email": "b@example.com"},
            ],
        },
    )

    assert response.status_code == 201
    assert response.json() == {"webinar_pk": 11, "lead_ids": [100, 101]}
    _, webinar_params = db.statements("INSERT INTO zoom_webinar ")[0]
    assert webinar_params[:2] == (987654321, "")
    registrant_inserts = db.statements("INSERT INTO zoom_webinar_registrant")
    assert [params[2] for _, params in registrant_inserts] == ["r1", "r2"]
    assert registrant_inserts[0][1][1] == 11


@pytest.mark.parametrize(
    "body",
    [
        {"webinar": {"id": 1}},
        {"webinar": {"id": 1}, "registrants": "r1"},
        {"webinar": {"topic": "no id"}, "registrants": []},
    ],
)
def test_zoom_webinar_rejects_invalid_body(
    db: FakeDatabase, client: TestClient, body: dict[str, Any]
) -> None:
    assert client.post("/zoomWebinarLeads", json=body).status_code == 422
    assert db.executed == []


def test_zoom_registrant_requires_email(db: FakeDatabase, client: TestClient) -> None:
    response = client.post(
        "/zoomWebinarLeads", json={"webinar": {"id": 1}, "registrants": [{"id": "r1"}]}
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "registrants[0]: Missing required field: email"
    assert db.executed == []


def test_web_scraping_batch_writes_all_leads(db: FakeDatabase, client: TestClient) -> None:
    db.fetchone_results = [(1,), (9,), (42,), (43,)]

    response = client.post(
        "/webScrapingLeads",
        json=[
            {"lead_type": "company", "email": "a@acme.example", "company": {"domain": "acme.example"}},
            {"email": "b@example.com"},
        ],
    )

    assert response.status_code == 201
    assert response.json() == [
        {"lead_id": 42, "company_id": 9},
        {"lead_id": 43, "company_id": None},
    ]
    assert len(db.statements("INSERT INTO web_scraping_company")) == 1
    assert len(db.statements("INSERT INTO web_scraping_lead")) == 2
    assert len(db.statements("SELECT lead_source_id")) == 1


def test_bitrix_batch_writes_all_leads(db: FakeDatabase, client: TestClient) -> None:
    db.fetchone_results = [(2,), (77,), (78,)]

    response = client.post(
        "/bitrixLeads",
        json=[
            {"id": 1, "createdTime": "2026-10-01T10:00:00Z"},
            {"id": 2, "createdTime": "2026-10-02T10:00:00Z"},
        ],
    )

    assert response.status_code == 201
    assert response.json() == [
        {"lead_id": 77, "bitrix_lead_id": 1},
        {"lead_id": 78, "bitrix_lead_id": 2},
    ]
    assert [params[1] for _, params in db.statements("INSERT INTO bitrix_lead")] == [1, 2]


def test_zoom_batch_writes_each_webinar(db: FakeDatabase, client: TestClient) -> None:
    db.fetchone_results = [(3,), (11,), (100,), (12,)]

    response = client.post(
        "/zoomWebinarLeads",
        json=[
            {"webinar": {"id": 1}, "registrants": [{"id": "r1", "email": "a@example.com"}]},
            {"webinar": {"id": 2}, "registrants": []},
        ],
    )

    assert response.status_code == 201
    assert response.json() == [
        {"webinar_pk": 11, "lead_ids": [100]},
        {"webinar_pk": 12, "lead_ids": []},
    ]


def test_batch_rejects_whole_request_when_one_record_is_invalid(
    db: FakeDatabase, client: TestClient
) -> None:
    response = client.post(
        "/bitrixLeads",
        json=[{"id": 1, "createdTime": "2026-10-01T10:00:00Z"}, {"id": 2}],
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "[1]: Missing required field: createdTime"
    assert db.executed == []


@pytest.mark.parametrize("path", ["/webScrapingLeads", "/bitrixLeads", "/zoomWebinarLeads"])
def test_batch_rejects_empty_array(db: FakeDatabase, client: TestClient, path: str) -> None:
    assert client.post(path, json=[]).status_code == 422
    assert db.executed == []


def test_batch_rejects_too_many_records(
    db: FakeDatabase, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "MAX_BATCH_SIZE", 2)
    body = [{"id": i, "createdTime": "2026-10-01T10:00:00Z"} for i in range(3)]

    assert client.post("/bitrixLeads", json=body).status_code == 413
    assert db.executed == []


def test_batch_rejects_non_object_items(db: FakeDatabase, client: TestClient) -> None:
    assert client.post("/bitrixLeads", json=[1, 2]).status_code == 422
    assert db.executed == []


def test_file_upload_writes_batch_and_leads(db: FakeDatabase, client: TestClient) -> None:
    db.fetchone_results = [(4,), (401,), (4001,), (4002,)]
    harry = {
        "first_name": "Harry ", "last_name": "Potter", "email": "hp@gmai.com",
        "phone": "65664545", "address_line1": "5245 Address ln", "address_line2": "",
        "city": "Dallas", "state": "TX", "country": "USA", "zip_code": "96524",
        "company_name": "", "job_title": "",
    }

    response = client.post(
        "/fileUploadLeads",
        json={
            "file_name": "leads.csv",
            "uploaded_by": "ops@example.com",
            "records": [harry, {"email": "b@example.com"}],
        },
    )

    assert response.status_code == 201
    assert response.json() == {"upload_id": 401, "row_count": 2, "lead_ids": [4001, 4002]}
    assert db.statements("SELECT lead_source_id")[0][1] == ("FILE_UPLOAD",)
    assert db.statements("INSERT INTO file_upload_batch")[0][1] == (
        "leads.csv", "ops@example.com", 2
    )
    lead_inserts = db.statements("INSERT INTO file_upload_lead")
    assert lead_inserts[0][1][:-1] == (
        4, 401, "Harry", "Potter", "hp@gmai.com", "65664545", "5245 Address ln", None,
        "Dallas", "TX", "USA", "96524", None, None,
    )
    assert lead_inserts[0][1][-1].obj == harry  # raw_payload keeps the original row
    assert lead_inserts[1][1][4] == "b@example.com"


def test_file_upload_accepts_camel_case_and_numbers(db: FakeDatabase, client: TestClient) -> None:
    db.fetchone_results = [(4,), (401,), (4001,)]

    response = client.post(
        "/fileUploadLeads",
        json={
            "fileName": "leads.xlsx",
            "records": [{"firstName": "Alex", "email": "a@example.com", "zipCode": 75001}],
        },
    )

    assert response.status_code == 201
    assert db.statements("INSERT INTO file_upload_batch")[0][1] == ("leads.xlsx", None, 1)
    _, params = db.statements("INSERT INTO file_upload_lead")[0]
    assert (params[2], params[4], params[11]) == ("Alex", "a@example.com", "75001")


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({}, "records must be a JSON array"),
        ({"records": "x"}, "records must be a JSON array"),
        ({"records": []}, "records must contain at least one record"),
        ({"records": [1]}, "records[0]: Each record must be an object"),
        ({"records": [{"email": "  "}]}, "records[0]: Missing required field: email"),
        ({"records": [{"email": "not-an-email"}]}, "records[0]: email is not a valid email address"),
    ],
)
def test_file_upload_rejects_invalid_body(
    db: FakeDatabase, client: TestClient, body: dict[str, Any], detail: str
) -> None:
    response = client.post("/fileUploadLeads", json=body)

    assert response.status_code == 422
    assert response.json()["detail"] == detail
    assert db.executed == []


def test_file_upload_rejects_too_many_records(
    db: FakeDatabase, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "MAX_BATCH_SIZE", 2)
    records = [{"email": f"user{i}@example.com"} for i in range(3)]

    assert client.post("/fileUploadLeads", json={"records": records}).status_code == 413
    assert db.executed == []
