from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from zohoexport._zoho.exceptions import ZohoAPIError
from zohoexport.api import create_app
from zohoexport.app import ZohoExportApp, build_leads_query
from zohoexport.config import AppSettings


def make_settings(**overrides):
    values = {"rds_host": "host", "rds_database": "db", "rds_user": "user", "rds_password": "password"}
    return AppSettings(**(values | overrides), _env_file=None)


def test_build_leads_query_uses_timestamp_day_range():
    query = build_leads_query("created_at")

    assert "created_at >= %s" in query
    assert "created_at < %s" in query
    assert "email IS NOT NULL" in query
    assert query.endswith("LIMIT %s")


def test_build_leads_query_rejects_sql_identifier_injection():
    with pytest.raises(ValueError):
        build_leads_query("created_at; DROP TABLE leads")


def test_settings_loads_date_filter():
    settings = make_settings(zoho_list_key="LISTKEY")

    assert settings.leads_timestamp_column == "created_at"


class FakeLists:
    def __init__(self, events, existing=True) -> None:
        self.events = events
        self.existing = existing
        self.fail_create = False

    def all(self, *, from_index, range_):
        self.events.append(("lists", from_index))
        lists = [SimpleNamespace(listkey="LISTKEY", listname="Existing")] if self.existing else []
        return lists[from_index - 1 : from_index - 1 + range_]

    def create(self, *, name, emails):
        self.events.append(("list_create", name, emails))
        if self.fail_create:
            raise RuntimeError("list create failed")
        return SimpleNamespace(listkey="NEWKEY", listname=name)

    def add_emails(self, list_key, emails):
        self.events.append(("campaigns_add", list_key, list(emails)))
        return [SimpleNamespace(code="0", message="Added")]


class FakeClient:
    def __init__(self, *, existing_list=True) -> None:
        self.events = []
        self.lists = FakeLists(self.events, existing=existing_list)
        self.crm = FakeCRM(self.events)


class FakeLeadSource:
    def __init__(self, records):
        self.records = records
        self.requested_range = None
        self.limit = None

    def fetch_leads(self, start_date, end_date, limit):
        self.requested_range = (start_date, end_date)
        self.limit = limit
        return self.records[:limit]


class FakeCRM:
    def __init__(self, events):
        self.events = events
        self.batch_sizes = {"Leads": []}
        self.duplicate_check_fields = None

    def upsert_records(self, module, records, *, duplicate_check_fields):
        self.events.append((module, len(records)))
        self.batch_sizes[module].append(len(records))
        self.duplicate_check_fields = duplicate_check_fields
        results = []
        for record in records:
            if record.get("Email") == "bad@example.com":
                results.append({"status": "failed", "error": "invalid"})
            else:
                results.append({"status": "success", "action": "insert", "id": f"{module}-{record['Email']}"})
        return results


def test_export_upserts_leads_then_adds_to_campaigns():
    client = FakeClient()
    service = ZohoExportApp(
        settings=make_settings(zoho_list_key="LISTKEY"), lead_source=FakeLeadSource([]), zoho_client=client
    )
    statuses = service.export_records(
        [
            {"email": "ada@example.com", "first_name": "Ada", "last_name": "Lovelace"},
            {"email": "bad@example.com", "last_name": "Duplicate"},
            {"email": None},
        ],
        list_key="LISTKEY",
    )

    assert statuses[0]["status"] == "success"
    assert statuses[0]["lead"]["id"] == "Leads-ada@example.com"
    assert "contact" not in statuses[0]
    assert statuses[0]["campaigns"]["status"] == "success"
    assert statuses[1]["lead"]["status"] == "failed"
    assert statuses[1]["campaigns"]["status"] == "skipped"
    assert statuses[2]["error"] == "missing email"
    assert client.crm.duplicate_check_fields == ["Email"]
    assert client.events.index(("Leads", 2)) < client.events.index(("campaigns_add", "LISTKEY", ["ada@example.com"]))


def test_export_creates_list_after_leads_and_batches_crm_and_campaigns():
    client = FakeClient(existing_list=False)
    service = ZohoExportApp(settings=make_settings(), lead_source=FakeLeadSource([]), zoho_client=client)
    records = [{"email": f"lead{index}@example.com", "last_name": f"Lead {index}"} for index in range(101)]

    statuses = service.export_records(records, list_name="New List")

    assert len(statuses) == 101
    assert client.events[0] == ("lists", 1)
    assert client.events[1:4] == [("Leads", 100), ("Leads", 1), ("list_create", "New List", ["lead0@example.com"])]
    assert client.crm.batch_sizes == {"Leads": [100, 1]}
    campaign_calls = [event for event in client.events if event[0] == "campaigns_add"]
    assert [len(event[2]) for event in campaign_calls] == [10] * 10
    assert statuses[0]["campaigns"]["message"] == "Added while creating the new Campaigns list"
    assert all(status["status"] == "success" for status in statuses)


def test_export_seeds_new_list_with_first_successful_lead():
    client = FakeClient(existing_list=False)
    service = ZohoExportApp(settings=make_settings(), lead_source=FakeLeadSource([]), zoho_client=client)

    statuses = service.export_records(
        [{"email": "bad@example.com", "last_name": "Bad"}, {"email": "ada@example.com", "last_name": "Lovelace"}],
        list_name="New List",
    )

    assert ("list_create", "New List", ["ada@example.com"]) in client.events
    assert statuses[0]["campaigns"]["status"] == "skipped"
    assert statuses[1]["status"] == "success"


def test_export_reports_list_creation_failure_per_record():
    client = FakeClient(existing_list=False)
    client.lists.fail_create = True
    service = ZohoExportApp(settings=make_settings(), lead_source=FakeLeadSource([]), zoho_client=client)

    statuses = service.export_records(
        [{"email": f"lead{index}@example.com", "last_name": "Lead"} for index in range(3)], list_name="New List"
    )

    assert [status["campaigns"]["status"] for status in statuses] == ["failed"] * 3
    assert all(status["lead"]["status"] == "success" for status in statuses)
    assert not any(event[0] == "campaigns_add" for event in client.events)


def test_export_requires_list_before_writing_to_crm():
    client = FakeClient(existing_list=False)
    service = ZohoExportApp(settings=make_settings(), lead_source=FakeLeadSource([]), zoho_client=client)

    with pytest.raises(ValueError, match="list_key or list_name"):
        service.export_records([{"email": "ada@example.com", "last_name": "Lovelace"}], list_key="MISSING")

    assert client.crm.batch_sizes == {"Leads": []}


def test_export_uses_email_local_part_when_last_name_is_missing():
    client = FakeClient()
    service = ZohoExportApp(settings=make_settings(), lead_source=FakeLeadSource([]), zoho_client=client)

    statuses = service.export_records([{"email": "hello@example.com", "first_name": None, "last_name": None}], list_key="LISTKEY")

    assert statuses[0]["status"] == "success"
    assert ZohoExportApp._prepare_record({"email": "hello@example.com"})["crm_record"]["Last_Name"] == "hello"


def test_export_rejects_more_than_max_records():
    client = FakeClient()
    service = ZohoExportApp(
        settings=make_settings(export_max_records=2), lead_source=FakeLeadSource([]), zoho_client=client
    )

    with pytest.raises(ValueError, match="At most 2 records"):
        service.export_records([{"email": f"l{index}@example.com", "last_name": "L"} for index in range(3)])

    assert client.events == []


def test_shared_zoho_client_is_created_once(monkeypatch):
    created = []

    def factory():
        created.append(FakeClient())
        return created[-1]

    monkeypatch.setattr("zohoexport.app.ZohoCampaignsClient", factory)
    service = ZohoExportApp(settings=make_settings(), lead_source=FakeLeadSource([]))

    service.list_campaign_lists()
    service.list_campaign_lists()

    assert len(created) == 1


def test_list_campaign_lists_reads_all_pages():
    pages = [
        [SimpleNamespace(listkey=f"KEY-{index}", listname=f"List {index}") for index in range(100)],
        [SimpleNamespace(listkey="KEY-100", listname="List 100")],
    ]
    calls = []

    class PagedLists:
        def all(self, *, from_index, range_):
            calls.append(from_index)
            return pages.pop(0)

    class FakeZohoClient:
        lists = PagedLists()

    service = ZohoExportApp(settings=make_settings(), lead_source=FakeLeadSource([]), zoho_client=FakeZohoClient())

    results = service.list_campaign_lists()

    assert len(results) == 101
    assert results[-1] == {"list_id": "KEY-100", "list_name": "List 100"}
    assert calls == [1, 101]


def test_fetch_records_uses_service_and_validates_range():
    records = [{"email": "ada@example.com"}]
    source = FakeLeadSource(records)
    service = ZohoExportApp(settings=make_settings(), lead_source=source)

    assert service.fetch_records(date(2026, 9, 1), date(2026, 9, 30)) == records
    assert source.requested_range == (date(2026, 9, 1), date(2026, 9, 30))
    with pytest.raises(ValueError):
        service.fetch_records(date(2026, 10, 1), date(2026, 9, 30))


def test_fetch_records_enforces_range_and_row_limits():
    source = FakeLeadSource([{"email": f"l{index}@example.com"} for index in range(3)])
    service = ZohoExportApp(settings=make_settings(records_max_days=30, records_max_rows=2), lead_source=source)

    with pytest.raises(ValueError, match="at most 30 days"):
        service.fetch_records(date(2026, 9, 1), date(2026, 10, 1))
    with pytest.raises(ValueError, match="More than 2 records"):
        service.fetch_records(date(2026, 9, 1), date(2026, 9, 30))
    assert source.limit == 3


class FakeService:
    def __init__(self):
        self.export_args = None

    def fetch_records(self, start_date, end_date):
        return [{"email": "ada@example.com"}]

    def list_campaign_lists(self):
        return [{"list_id": "LISTKEY", "list_name": "Existing"}]

    def export_records(self, records, *, list_key=None, list_name=None):
        self.export_args = (records, list_key, list_name)
        return [{"email": records[0]["email"], "status": "success"}]


def test_http_service_exposes_fetch_and_export_routes():
    service = FakeService()
    client = TestClient(create_app(service))

    fetched = client.get("/records", params={"start_date": "2026-09-01", "end_date": "2026-09-30"})
    lists = client.get("/zoho/lists")
    exported = client.post(
        "/zoho/export",
        json={"records": [{"email": "ada@example.com"}], "list_key": "LISTKEY", "list_name": "Existing"},
    )

    assert fetched.status_code == 200
    assert fetched.json() == [{"email": "ada@example.com"}]
    assert lists.status_code == 200
    assert lists.json() == [{"list_id": "LISTKEY", "list_name": "Existing"}]
    assert exported.status_code == 200
    assert exported.json() == {
        "results": [{"email": "ada@example.com", "status": "success"}],
        "total": 1,
        "succeeded": 1,
        "failed": 0,
    }
    assert service.export_args == ([{"email": "ada@example.com"}], "LISTKEY", "Existing")

def test_http_health_and_error_mapping():
    class FailingService(FakeService):
        def fetch_records(self, start_date, end_date):
            raise ValueError("start_date must be on or before end_date")

        def list_campaign_lists(self):
            raise ZohoAPIError("Invalid list", code="2501")

    client = TestClient(create_app(FailingService()))

    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/records", params={"start_date": "2026-10-01", "end_date": "2026-09-30"}).status_code == 422
    lists = client.get("/zoho/lists")
    assert lists.status_code == 502
    assert "Invalid list" in lists.json()["detail"]
