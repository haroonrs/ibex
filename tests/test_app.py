from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from zohoexport._zoho.exceptions import ZohoAPIError
from zohoexport.api import create_app
from zohoexport.app import DEFAULT_LEAD_FIELDS, ZohoExportApp
from zohoexport.config import AppSettings


def make_settings(**overrides):
    return AppSettings(**overrides, _env_file=None)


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


def test_shared_zoho_client_is_created_once(monkeypatch):
    created = []

    def factory():
        created.append(SimpleNamespace(lists=FakeLists([])))
        return created[-1]

    monkeypatch.setattr("zohoexport.app.ZohoCampaignsClient", factory)
    service = ZohoExportApp(settings=make_settings())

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

    service = ZohoExportApp(settings=make_settings(), zoho_client=FakeZohoClient())

    results = service.list_campaign_lists()

    assert len(results) == 101
    assert results[-1] == {"list_id": "KEY-100", "list_name": "List 100"}
    assert calls == [1, 101]


class FakeService:
    def get_leads(self, created_from, created_to):
        self.leads_args = (created_from, created_to)
        return {"data": [{"Last_Name": "Lovelace", "Email": "ada@example.com"}], "info": {"count": 1}}

    def list_campaign_lists(self):
        return [{"list_id": "LISTKEY", "list_name": "Existing"}]


def test_http_service_exposes_leads_and_list_routes():
    service = FakeService()
    client = TestClient(create_app(service))

    fetched = client.get("/zoho/crm/v8/Leads", params={"created_from": "2026-10-01", "created_to": "2026-10-05"})
    lists = client.get("/zoho/lists")

    assert fetched.status_code == 200
    assert fetched.json() == {
        "data": [{"Last_Name": "Lovelace", "Email": "ada@example.com"}],
        "info": {"count": 1},
    }
    assert service.leads_args == ("2026-10-01", "2026-10-05")
    assert lists.status_code == 200
    assert lists.json() == [{"list_id": "LISTKEY", "list_name": "Existing"}]


def test_http_health_error_mapping_and_removed_routes():
    class FailingService(FakeService):
        def get_leads(self, created_from, created_to):
            raise ZohoAPIError("Invalid list", code="2501")

    client = TestClient(create_app(FailingService()))

    assert client.get("/health").json() == {"status": "ok"}
    leads = client.get("/zoho/crm/v8/Leads", params={"created_from": "2026-10-01", "created_to": "2026-10-05"})
    assert leads.status_code == 502
    assert "Invalid list" in leads.json()["detail"]
    assert client.post("/zoho/export", json={"records": []}).status_code == 404
    assert client.post("/zoho/crm/v8/Leads/upsert", json={"data": []}).status_code == 404


class FakeLeadsCRM:
    """Simulates Zoho search per module: at most 2000 records per criteria, 200 per page max."""

    def __init__(self, leads=(), contacts=()):
        self.records = {"Leads": sorted(leads), "Contacts": sorted(contacts)}
        self.calls = []

    def search_records(self, module, *, criteria, fields, page=None, per_page=None):
        self.calls.append((module, criteria, fields, page, per_page))
        start, end = (datetime.fromisoformat(value) for value in criteria.split(":between:")[1].rstrip(")").split(","))
        matches = [
            {
                "id": f"{module}-{index}",
                "Created_Time": created.isoformat(),
                "Email": f"{module.lower()}{index}@example.com",
                "Mailing_City": "Dallas",
                "Account_Name": {"name": "Acme", "id": "9"},
                "Contact_Status": "Active",
            }
            for index, created in enumerate(self.records[module])
            if start <= created <= end
        ]
        offset = (page - 1) * per_page
        assert page * per_page <= 2000
        return {
            "data": matches[offset : offset + per_page],
            "info": {"count": len(matches[offset : offset + per_page]), "more_records": len(matches) > offset + per_page},
        }


def make_leads_service(crm, **settings):
    return ZohoExportApp(settings=make_settings(**settings), zoho_client=SimpleNamespace(crm=crm))


def test_get_leads_returns_leads_and_contacts_with_module_and_shared_keys():
    utc = timezone.utc
    crm = FakeLeadsCRM(
        leads=[datetime(2026, 10, 1, 1, tzinfo=utc), datetime(2026, 10, 9, tzinfo=utc)],
        contacts=[datetime(2026, 10, 2, tzinfo=utc)],
    )
    service = make_leads_service(crm, crm_timezone="Asia/Kolkata")

    result = service.get_leads(created_from="2026-10-01", created_to="2026-10-05")

    criteria = "(Created_Time:between:2026-10-01T00:00:00+05:30,2026-10-05T23:59:59+05:30)"
    assert crm.calls == [
        (
            "Leads",
            criteria,
            "First_Name,Last_Name,Full_Name,Email,Phone,Mobile,Company,Street,City,State,Zip_Code,Country,"
            "Lead_Source,Lead_Status,Created_Time,Modified_Time",
            1,
            200,
        ),
        (
            "Contacts",
            criteria,
            "First_Name,Last_Name,Full_Name,Email,Phone,Mobile,Account_Name,Mailing_Street,Mailing_City,"
            "Mailing_State,Mailing_Zip,Mailing_Country,Lead_Source,Contact_Status,Created_Time,Modified_Time",
            1,
            200,
        ),
    ]
    assert result["info"] == {"count": 2, "more_records": False}
    contact, lead = result["data"]
    expected_keys = {"id", "Module", *DEFAULT_LEAD_FIELDS.split(",")}
    assert set(contact) == set(lead) == expected_keys
    assert contact["Module"] == "Contacts"
    assert (contact["Company"], contact["City"], contact["Lead_Status"]) == ("Acme", "Dallas", "Active")
    assert (lead["Module"], lead["id"], lead["Email"], lead["City"]) == ("Leads", "Leads-0", "leads0@example.com", None)


def test_get_leads_pages_and_splits_ranges_over_zoho_search_cap():
    utc = timezone.utc
    base = datetime(2026, 10, 1, tzinfo=utc)
    crm = FakeLeadsCRM(leads=[base + timedelta(minutes=minute) for minute in range(4500)])
    service = make_leads_service(crm)

    result = service.get_leads(created_from="2026-10-01", created_to="2026-10-05T23:59:59Z")

    assert result["info"]["count"] == 4500
    assert len({record["id"] for record in result["data"]}) == 4500
    assert all(call[4] == 200 and call[3] <= 10 for call in crm.calls)


@pytest.mark.parametrize(
    "created_from, created_to, message",
    [
        ("10/01/2026", "2026-10-05", "created_from must be"),
        ("2026-10-01", "", "created_to must be"),
        ("2026-10-05", "2026-10-01", "must not be after"),
    ],
)
def test_get_leads_rejects_invalid_dates(created_from, created_to, message):
    service = make_leads_service(FakeLeadsCRM())

    with pytest.raises(ValueError, match=message):
        service.get_leads(created_from=created_from, created_to=created_to)


def test_http_leads_route_requires_dates_and_maps_validation_errors():
    client = TestClient(create_app(FakeService()))
    assert client.get("/zoho/crm/v8/Leads").status_code == 422
    assert client.get("/zoho/crm/v8/Leads", params={"created_from": "2026-10-01"}).status_code == 422

    class RejectingService(FakeService):
        def get_leads(self, created_from, created_to):
            raise ValueError("created_from must be YYYY-MM-DD or an ISO 8601 datetime")

    rejected = TestClient(create_app(RejectingService())).get(
        "/zoho/crm/v8/Leads", params={"created_from": "x", "created_to": "y"}
    )
    assert rejected.status_code == 422
    assert "created_from must be" in rejected.json()["detail"]


class RecordingCRM:
    def __init__(self):
        self.upserts = []

    def upsert_records(self, module, records, *, duplicate_check_fields):
        self.upserts.append((module, records, duplicate_check_fields))
        return [{"status": "success", "action": "insert", "id": f"{module}-{index}"} for index, _ in enumerate(records)]


class Dumped(SimpleNamespace):
    def model_dump(self, mode=None):
        return dict(self.__dict__)


class RecordingCampaigns:
    def __init__(self):
        self.calls = []

    def recent(self, *, status, from_index, range_):
        self.calls.append(("recent", status, from_index, range_))
        return [Dumped(campaign_key="C1", campaign_name="Webinar")]

    def create(self, **kwargs):
        self.calls.append(("create", kwargs))
        return SimpleNamespace(campaign_key="NEWCAMPAIGN", message="Campaign created")

    def details(self, campaign_key):
        self.calls.append(("details", campaign_key))
        return Dumped(campaign_status="Draft")

    def send(self, campaign_key):
        self.calls.append(("send", campaign_key))
        return Dumped(campaign_status="Sent")

    def schedule(self, campaign_key, **kwargs):
        self.calls.append(("schedule", campaign_key, kwargs))
        return Dumped(campaign_status="Scheduled")


def make_workflow_service(**settings):
    events = []
    client = SimpleNamespace(crm=RecordingCRM(), lists=FakeLists(events), campaigns=RecordingCampaigns())
    return ZohoExportApp(settings=make_settings(**settings), zoho_client=client), client, events


def test_upsert_contacts_maps_shared_keys_and_drops_read_only_fields():
    service, client, _ = make_workflow_service()

    results = service.upsert_contacts(
        [
            {"email": "ada@example.com", "first_name": "Ada", "Phone": "+1", "City": "Dallas", "Lead_Status": "Active"},
            # A record as returned by GET /zoho/crm/v8/Leads can be sent back unchanged.
            {
                "id": "123",
                "Module": "Leads",
                "Email": "alan@example.com",
                "Last_Name": "Turing",
                "Full_Name": "Alan Turing",
                "Company": "Acme",
                "Zip_Code": "75001",
                "Created_Time": "2026-10-01T00:00:00+00:00",
                "Modified_Time": "2026-10-01T00:00:00+00:00",
            },
            {"email": "not-an-email"},
        ]
    )

    module, records, duplicate_check_fields = client.crm.upserts[0]
    assert module == "Contacts"
    assert duplicate_check_fields == ["Email"]
    assert records == [
        {
            "Last_Name": "ada",
            "Email": "ada@example.com",
            "First_Name": "Ada",
            "Phone": "+1",
            "Mailing_City": "Dallas",
            "Contact_Status": "Active",
        },
        {"Last_Name": "Turing", "Email": "alan@example.com", "Mailing_Zip": "75001"},
    ]
    assert [result["status"] for result in results] == ["success", "success", "failed"]
    assert results[0]["contact"]["id"] == "Contacts-0"
    assert results[2] == {
        "email": "not-an-email",
        "status": "failed",
        "error": "invalid email address",
        "contact": {"status": "skipped"},
    }


def test_add_to_list_adds_existing_list_and_creates_missing_list():
    service, _, events = make_workflow_service()

    emails = [f"user{index}@example.com" for index in range(12)] + ["user0@example.com", "bad"]
    existing = service.add_to_list(emails, list_key="LISTKEY")
    assert existing["list_key"] == "LISTKEY"
    assert (existing["total"], existing["succeeded"], existing["failed"]) == (13, 12, 1)
    assert [event[0] for event in events] == ["lists", "campaigns_add", "campaigns_add"]

    events.clear()
    created = service.add_to_list(["new1@example.com", "new2@example.com"], list_name="Fresh list")
    assert created["list_key"] == "NEWKEY"
    assert events[1:] == [
        ("list_create", "Fresh list", ["new1@example.com"]),
        ("campaigns_add", "NEWKEY", ["new2@example.com"]),
    ]


def test_add_to_list_requires_emails_and_a_list():
    service, _, _ = make_workflow_service()

    with pytest.raises(ValueError, match="at least one address"):
        service.add_to_list(["  "], list_key="LISTKEY")
    with pytest.raises(ValueError, match="list_key or list_name"):
        service.add_to_list(["a@example.com"], list_key="MISSING")


def test_create_campaign_validates_and_forwards_fields():
    service, client, _ = make_workflow_service()

    created = service.create_campaign(
        campaign_name=" October webinar ",
        subject="Join us",
        from_email="team@example.com",
        from_name="Team",
        list_keys=["LISTKEY", " "],
        content_url="https://example.com/email.html",
    )

    assert created == {"campaign_key": "NEWCAMPAIGN", "message": "Campaign created"}
    assert client.campaigns.calls == [
        (
            "create",
            {
                "campaign_name": "October webinar",
                "subject": "Join us",
                "from_email": "team@example.com",
                "from_name": "Team",
                "list_keys": ["LISTKEY"],
                "content_url": "https://example.com/email.html",
            },
        )
    ]
    base = {
        "campaign_name": "x",
        "subject": "y",
        "from_email": "team@example.com",
        "list_keys": ["L"],
        "content_url": "https://e.com",
    }
    for overrides, message in [
        ({"subject": " "}, "subject"),
        ({"list_keys": []}, "list_keys"),
        ({"content_url": "file:///tmp/a.html"}, "content_url"),
        ({"from_email": "team"}, "from_email"),
    ]:
        with pytest.raises(ValueError, match=message):
            service.create_campaign(**{**base, **overrides})


def test_send_campaign_now_or_scheduled_in_local_time():
    service, client, _ = make_workflow_service(crm_timezone="Asia/Kolkata")

    assert service.send_campaign("C1") == {"campaign_status": "Sent"}
    assert service.send_campaign("C1", schedule_at="2099-01-02T13:05") == {"campaign_status": "Scheduled"}
    service.send_campaign("C1", schedule_at="2099-01-02T00:30", timezone="America/Chicago")

    assert client.campaigns.calls[0] == ("send", "C1")
    assert client.campaigns.calls[1] == (
        "schedule",
        "C1",
        {"date": "01/02/2099", "hour": 1, "minute": 5, "am_pm": "PM", "sending_tz": "Asia/Kolkata"},
    )
    assert client.campaigns.calls[2][2] == {
        "date": "01/02/2099",
        "hour": 12,
        "minute": 30,
        "am_pm": "AM",
        "sending_tz": "America/Chicago",
    }


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"schedule_at": "2099-01-02T13:07"}, "5-minute steps"),
        ({"schedule_at": "2000-01-02T13:05"}, "in the future"),
        ({"schedule_at": "2099-01-02T13:05+05:30"}, "must not include an offset"),
        ({"schedule_at": "tomorrow"}, "local date and time"),
        ({"schedule_at": "2099-01-02T13:05", "timezone": "Mars/Base"}, "Unknown timezone"),
        ({"timezone": "UTC"}, "only valid together"),
    ],
)
def test_send_campaign_rejects_invalid_schedules(kwargs, message):
    service, client, _ = make_workflow_service()

    with pytest.raises(ValueError, match=message):
        service.send_campaign("C1", **kwargs)
    assert client.campaigns.calls == []


def test_http_contacts_lists_and_campaign_routes():
    service, client, _ = make_workflow_service()
    http = TestClient(create_app(service))

    contacts = http.post("/zoho/crm/contacts", json={"records": [{"email": "ada@example.com"}]})
    members = http.post("/zoho/lists/members", json={"emails": ["ada@example.com"], "list_key": "LISTKEY"})
    campaigns = http.get("/zoho/campaigns", params={"status": "sent", "range": 5})
    created = http.post(
        "/zoho/campaigns",
        json={
            "campaign_name": "Webinar",
            "subject": "Join us",
            "from_email": "team@example.com",
            "list_keys": ["LISTKEY"],
            "content_url": "https://example.com/email.html",
        },
    )
    details = http.get("/zoho/campaigns/NEWCAMPAIGN")
    sent = http.post("/zoho/campaigns/NEWCAMPAIGN/send")
    scheduled = http.post("/zoho/campaigns/NEWCAMPAIGN/send", json={"schedule_at": "2099-01-02T09:00"})
    bad_schedule = http.post("/zoho/campaigns/NEWCAMPAIGN/send", json={"schedule_at": "2099-01-02T09:01"})
    bad_status = http.get("/zoho/campaigns", params={"status": "nope"})

    assert contacts.status_code == 200
    assert contacts.json()["succeeded"] == 1
    assert members.status_code == 200
    assert members.json()["succeeded"] == 1
    assert campaigns.json() == [{"campaign_key": "C1", "campaign_name": "Webinar"}]
    assert client.campaigns.calls[0] == ("recent", "sent", 1, 5)
    assert created.json() == {"campaign_key": "NEWCAMPAIGN", "message": "Campaign created"}
    assert details.json() == {"campaign_status": "Draft"}
    assert sent.json() == {"campaign_status": "Sent"}
    assert scheduled.json() == {"campaign_status": "Scheduled"}
    assert bad_schedule.status_code == 422
    assert bad_status.status_code == 422


def test_upsert_contacts_rejects_more_than_max_records_before_calling_zoho():
    service, client, _ = make_workflow_service(export_max_records=2)

    with pytest.raises(ValueError, match="At most 2 records"):
        service.upsert_contacts([{"email": f"c{index}@example.com"} for index in range(3)])
    assert client.crm.upserts == []


def test_add_to_list_reports_list_creation_failure_per_email():
    service, client, events = make_workflow_service()
    client.lists.existing = False
    client.lists.fail_create = True

    result = service.add_to_list(["a@example.com", "b@example.com"], list_name="New list")

    assert result["list_key"] is None
    assert result["failed"] == 2
    assert all(row["error"] == "list create failed" for row in result["results"])
    assert [event[0] for event in events] == ["lists", "list_create"]
