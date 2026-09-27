from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from zohoexport.api import create_app
from zohoexport.app import ZohoExportApp, build_leads_query
from zohoexport.config import AppSettings


def test_build_leads_query_uses_timestamp_day_range():
    query = build_leads_query("created_at")

    assert "created_at >= %s" in query
    assert "created_at < %s" in query
    assert "email IS NOT NULL" in query


def test_build_leads_query_rejects_sql_identifier_injection():
    with pytest.raises(ValueError):
        build_leads_query("created_at; DROP TABLE leads")


def test_settings_loads_date_filter():
    settings = AppSettings(
        rds_host="host",
        rds_database="db",
        rds_user="user",
        rds_password="password",
        zoho_list_key="LISTKEY",
        _env_file=None,
    )

    assert settings.leads_timestamp_column == "created_at"


class FakeLists:
    def __init__(self, events, existing=True) -> None:
        self.events = events
        self.existing = existing
        self.calls: list[tuple] = []

    def all(self, *, from_index, range_):
        self.events.append(("lists", from_index))
        lists = [SimpleNamespace(listkey="LISTKEY", listname="Existing")] if self.existing else []
        return lists[from_index - 1 : from_index - 1 + range_]

    def create(self, *, name, emails):
        self.events.append(("list_create", name, emails))
        return SimpleNamespace(listkey="NEWKEY", listname=name)

    def add_emails(self, list_key, emails):
        self.events.append(("campaigns_add", list_key, list(emails)))
        return [SimpleNamespace(code="0", message="Added")]


class FakeClient:
    def __init__(self, *, existing_list=True) -> None:
        self.events = []
        self.lists = FakeLists(self.events, existing=existing_list)
        self.crm = FakeCRM(self.events)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


class FakeLeadSource:
    def __init__(self, records):
        self.records = records
        self.requested_range = None

    def fetch_leads(self, start_date, end_date):
        self.requested_range = (start_date, end_date)
        return self.records


class FakeCRM:
    def __init__(self, events):
        self.events = events
        self.batch_sizes = {"Leads": [], "Contacts": []}

    def create_records(self, module, records):
        self.events.append((module, len(records)))
        self.batch_sizes[module].append(len(records))
        results = []
        for record in records:
            if record.get("Email") == "bad@example.com" and module == "Leads":
                results.append({"status": "failed", "error": "duplicate"})
            else:
                results.append({"status": "success", "id": f"{module}-{record['Email']}"})
        return results


def test_export_creates_leads_then_contacts_then_campaigns(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr("zohoexport.app.ZohoCampaignsClient", lambda: client)
    settings = AppSettings(
        rds_host="host",
        rds_database="db",
        rds_user="user",
        rds_password="password",
        zoho_list_key="LISTKEY",
        zoho_source="test",
        _env_file=None,
    )
    service = ZohoExportApp(settings=settings, lead_source=FakeLeadSource([]))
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
    assert statuses[0]["contact"]["id"] == "Contacts-ada@example.com"
    assert statuses[0]["campaigns"]["status"] == "success"
    assert statuses[1]["lead"]["status"] == "failed"
    assert statuses[1]["contact"]["status"] == "skipped"
    assert statuses[2]["error"] == "missing email"
    assert client.events.index(("Leads", 2)) < client.events.index(("Contacts", 1))
    assert client.events.index(("Contacts", 1)) < client.events.index(("campaigns_add", "LISTKEY", ["ada@example.com"]))


def test_export_creates_list_first_and_batches_crm_and_campaigns(monkeypatch):
    client = FakeClient(existing_list=False)
    monkeypatch.setattr("zohoexport.app.ZohoCampaignsClient", lambda: client)
    settings = AppSettings(
        rds_host="host",
        rds_database="db",
        rds_user="user",
        rds_password="password",
        _env_file=None,
    )
    service = ZohoExportApp(settings=settings, lead_source=FakeLeadSource([]))
    records = [{"email": f"lead{index}@example.com", "last_name": f"Lead {index}"} for index in range(101)]

    statuses = service.export_records(records, list_name="New List")

    assert len(statuses) == 101
    assert client.events[0] == ("lists", 1)
    assert client.events[1] == ("list_create", "New List", ["lead0@example.com"])
    assert client.crm.batch_sizes == {"Leads": [100, 1], "Contacts": [100, 1]}
    campaign_calls = [event for event in client.events if event[0] == "campaigns_add"]
    assert [len(event[2]) for event in campaign_calls] == [10] * 10
    assert statuses[0]["campaigns"]["message"] == "Added while creating the new Campaigns list"
    assert all(status["status"] == "success" for status in statuses)
    assert client.events.index(("Contacts", 1)) < client.events.index(("campaigns_add", "NEWKEY", campaign_calls[0][2]))


def test_list_campaign_lists_reads_all_pages(monkeypatch):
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

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    client = FakeZohoClient()
    monkeypatch.setattr("zohoexport.app.ZohoCampaignsClient", lambda: client)

    results = ZohoExportApp().list_campaign_lists()

    assert len(results) == 101
    assert results[-1] == {"list_id": "KEY-100", "list_name": "List 100"}
    assert calls == [1, 101]


def test_fetch_records_uses_service_and_validates_range():
    records = [{"email": "ada@example.com"}]
    source = FakeLeadSource(records)
    service = ZohoExportApp(lead_source=source)

    assert service.fetch_records(date(2026, 9, 1), date(2026, 9, 30)) == records
    assert source.requested_range == (date(2026, 9, 1), date(2026, 9, 30))
    with pytest.raises(ValueError):
        service.fetch_records(date(2026, 10, 1), date(2026, 9, 30))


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