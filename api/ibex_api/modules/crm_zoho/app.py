"""Application workflow for Zoho CRM Leads and Contacts, Campaigns lists, and email campaigns."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta, tzinfo
import threading
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ._zoho.client import ZohoCampaignsClient
from ._zoho.crm import CRM_MAX_PER_PAGE, CRM_RECORD_BATCH_SIZE, CRM_SEARCH_MAX_RECORDS
from ._zoho.lists import BULK_EMAIL_BATCH

from .config import AppSettings

logger = logging.getLogger(__name__)

# Keys of every record returned by get_leads, named after the Leads fields.
DEFAULT_LEAD_FIELDS = (
    "First_Name,Last_Name,Full_Name,Email,Phone,Mobile,Company,"
    "Street,City,State,Zip_Code,Country,Lead_Source,Lead_Status,Created_Time,Modified_Time"
)
LEAD_FIELD_SOURCES = {name: name for name in DEFAULT_LEAD_FIELDS.split(",")}
# Contacts store the same data under other API names; Account_Name is a lookup.
CONTACT_FIELD_SOURCES = {
    **LEAD_FIELD_SOURCES,
    "Company": "Account_Name",
    "Street": "Mailing_Street",
    "City": "Mailing_City",
    "State": "Mailing_State",
    "Zip_Code": "Mailing_Zip",
    "Country": "Mailing_Country",
    "Lead_Status": "Contact_Status",
}
# Writing: keys handled explicitly, keys Zoho sets itself (as returned by
# get_leads), and Contacts renames for the shared Leads-style keys.
NAME_KEYS = {"email", "Email", "first_name", "First_Name", "last_name", "Last_Name"}
READ_ONLY_KEYS = {"id", "Module", "Full_Name", "Created_Time", "Modified_Time"}
CONTACT_WRITE_FIELDS = {
    key: source for key, source in CONTACT_FIELD_SOURCES.items() if source != key and key != "Company"
}
# Contacts link a company through the Account_Name lookup, which cannot be set from a plain name.
CONTACT_UNWRITABLE_KEYS = {"Company"}


class ZohoExportApp:
    """The sole application-level interface for reading records and exporting them to Zoho."""

    def __init__(
        self,
        settings: AppSettings | None = None,
        zoho_client: ZohoCampaignsClient | None = None,
    ) -> None:
        self.settings = settings or AppSettings()
        # One client per process keeps the OAuth token cached; Zoho allows only
        # 10 token refreshes per 10 minutes.
        self._zoho_client = zoho_client
        self._zoho_lock = threading.Lock()

    @property
    def zoho(self) -> ZohoCampaignsClient:
        if self._zoho_client is None:
            with self._zoho_lock:
                if self._zoho_client is None:
                    self._zoho_client = ZohoCampaignsClient()
        return self._zoho_client

    def close(self) -> None:
        if self._zoho_client is not None:
            self._zoho_client.close()

    def get_leads(self, created_from: str, created_to: str) -> dict[str, Any]:
        """Return every Lead and Contact whose ``Created_Time`` is within the inclusive range.

        Each record has ``id``, ``Module`` (``"Leads"`` or ``"Contacts"``), and
        the ``DEFAULT_LEAD_FIELDS`` keys; Contacts fields are mapped onto those
        keys via ``CONTACT_FIELD_SOURCES``. Records are sorted newest first and
        returned as ``{"data": [...], "info": {"count": n, "more_records": False}}``.
        """
        zone = ZoneInfo(self.settings.crm_timezone)
        start = _parse_datetime(created_from, zone, end_of_day=False, name="created_from")
        end = _parse_datetime(created_to, zone, end_of_day=True, name="created_to")
        if start > end:
            raise ValueError("created_from must not be after created_to")

        crm = self.zoho.crm
        records: dict[tuple[str, Any], dict[str, Any]] = {}
        for module, sources in (("Leads", LEAD_FIELD_SOURCES), ("Contacts", CONTACT_FIELD_SOURCES)):
            fields = ",".join(dict.fromkeys(sources.values()))
            for record in self._search_created_range(crm, module, fields, start, end):
                records.setdefault((module, record.get("id")), _normalize_person(record, module, sources))
        data = sorted(records.values(), key=lambda record: _created_sort_key(record, zone), reverse=True)
        return {"data": data, "info": {"count": len(data), "more_records": False}}

    @staticmethod
    def _search_created_range(
        crm: Any, module: str, fields: str, start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        """Page through Zoho's search API, halving the range when it exceeds Zoho's 2000-record cap."""
        criteria = (
            f"(Created_Time:between:{start.isoformat(timespec='seconds')},{end.isoformat(timespec='seconds')})"
        )
        records: list[dict[str, Any]] = []
        for page in range(1, CRM_SEARCH_MAX_RECORDS // CRM_MAX_PER_PAGE + 1):
            payload = crm.search_records(module, criteria=criteria, fields=fields, page=page, per_page=CRM_MAX_PER_PAGE)
            records.extend(payload.get("data") or [])
            if not (payload.get("info") or {}).get("more_records"):
                return records

        if end - start < timedelta(seconds=2):
            raise ValueError(f"More than 2000 {module} were created within one second; Zoho search cannot page further")
        middle = (start + (end - start) / 2).replace(microsecond=0)
        return ZohoExportApp._search_created_range(
            crm, module, fields, start, middle
        ) + ZohoExportApp._search_created_range(crm, module, fields, middle + timedelta(seconds=1), end)

    def upsert_contacts(self, records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Insert or update CRM Contacts matched on Email; one result per submitted record."""
        prepared = [self._prepare_record(record) for record in records]
        if len(prepared) > self.settings.export_max_records:
            raise ValueError(f"At most {self.settings.export_max_records} records can be written per request")
        outcomes = [
            {
                "email": item["email"],
                "status": "failed" if item["error"] else "pending",
                "error": item["error"],
                "contact": {"status": "skipped"},
            }
            for item in prepared
        ]
        valid_indexes = [index for index, item in enumerate(prepared) if not item["error"]]
        if valid_indexes:
            self._upsert_contacts(self.zoho, prepared, outcomes, valid_indexes)
        for outcome in outcomes:
            outcome["status"] = "success" if outcome["contact"]["status"] == "success" else "failed"
        return outcomes

    def list_campaign_lists(self) -> list[dict[str, str | None]]:
        return [
            {"list_id": mailing_list.listkey, "list_name": mailing_list.listname}
            for mailing_list in self._all_lists(self.zoho)
        ]

    def add_to_list(
        self,
        emails: Iterable[str],
        *,
        list_key: str | None = None,
        list_name: str | None = None,
    ) -> dict[str, Any]:
        """Add email addresses to a Campaigns list, creating the list from ``list_name`` if needed.

        The list is resolved by ``list_key``, then case-insensitive ``list_name``,
        then ``ZOHO_LIST_KEY``.
        """
        unique = list(dict.fromkeys(str(email or "").strip() for email in emails))
        unique = [email for email in unique if email]
        if not unique:
            raise ValueError("emails must contain at least one address")
        if len(unique) > self.settings.export_max_records:
            raise ValueError(f"At most {self.settings.export_max_records} emails can be added per request")

        client = self.zoho
        mailing_list = self._find_list(client, list_key, list_name)
        if mailing_list is None and (not list_name or not list_name.strip()):
            raise ValueError("A valid list_key or list_name is required")

        results = {email: {"status": "failed", "error": "invalid email address"} for email in unique if not _looks_like_email(email)}
        valid = [email for email in unique if email not in results]
        mailing_list, added = self._add_emails_to_list(client, mailing_list, list_name, valid)
        results.update(added)
        rows = [{"email": email, **results[email]} for email in unique]
        succeeded = sum(row["status"] == "success" for row in rows)
        return {
            "list_key": mailing_list.listkey if mailing_list else None,
            "list_name": mailing_list.listname if mailing_list else list_name,
            "results": rows,
            "total": len(rows),
            "succeeded": succeeded,
            "failed": len(rows) - succeeded,
        }

    def list_campaigns(self, *, status: str = "all", from_index: int = 1, range_: int = 20) -> list[dict[str, Any]]:
        campaigns = self.zoho.campaigns.recent(status=status, from_index=from_index, range_=range_)
        return [campaign.model_dump(mode="json") for campaign in campaigns]

    def create_campaign(
        self,
        *,
        campaign_name: str,
        subject: str,
        from_email: str,
        list_keys: list[str],
        content_url: str,
        from_name: str | None = None,
    ) -> dict[str, Any]:
        """Create a draft email campaign for ``list_keys`` whose HTML is fetched from ``content_url``."""
        required = {"campaign_name": campaign_name, "subject": subject, "from_email": from_email, "content_url": content_url}
        missing = [name for name, value in required.items() if not str(value or "").strip()]
        if missing:
            raise ValueError(f"Missing required campaign fields: {', '.join(missing)}")
        keys = [key.strip() for key in list_keys if key and key.strip()]
        if not keys:
            raise ValueError("list_keys must contain at least one Campaigns list key")
        if not content_url.strip().lower().startswith(("https://", "http://")):
            raise ValueError("content_url must be a public http(s) URL serving the email HTML")
        if not _looks_like_email(from_email.strip()):
            raise ValueError("from_email must be an email address")
        result = self.zoho.campaigns.create(
            campaign_name=campaign_name.strip(),
            subject=subject.strip(),
            from_email=from_email.strip(),
            from_name=_optional_text(from_name),
            list_keys=keys,
            content_url=content_url.strip(),
        )
        return {"campaign_key": result.campaign_key, "message": result.message}

    def campaign_details(self, campaign_key: str) -> dict[str, Any]:
        return self.zoho.campaigns.details(campaign_key).model_dump(mode="json")

    def send_campaign(
        self,
        campaign_key: str,
        *,
        schedule_at: str | None = None,
        timezone: str | None = None,
    ) -> dict[str, Any]:
        """Send a campaign now, or schedule it when ``schedule_at`` (local ``YYYY-MM-DDTHH:MM``) is given."""
        if not schedule_at:
            if timezone:
                raise ValueError("timezone is only valid together with schedule_at")
            return self.zoho.campaigns.send(campaign_key).model_dump(mode="json")

        zone_name = timezone or self.settings.crm_timezone
        try:
            zone = ZoneInfo(zone_name)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError(f"Unknown timezone {zone_name!r}") from exc
        try:
            when = datetime.fromisoformat(schedule_at.strip())
        except ValueError as exc:
            raise ValueError("schedule_at must be a local date and time such as 2026-10-10T09:30") from exc
        if when.tzinfo is not None:
            raise ValueError("schedule_at must not include an offset; pass timezone instead")
        if when.minute % 5 or when.second or when.microsecond:
            raise ValueError("Zoho schedules campaigns on 5-minute steps; use minutes 00, 05, ..., 55")
        if when.replace(tzinfo=zone) <= datetime.now(zone):
            raise ValueError("schedule_at must be in the future")
        hour = when.hour % 12 or 12
        result = self.zoho.campaigns.schedule(
            campaign_key,
            date=when.strftime("%m/%d/%Y"),
            hour=hour,
            minute=when.minute,
            am_pm="AM" if when.hour < 12 else "PM",
            sending_tz=zone_name,
        )
        return result.model_dump(mode="json")

    @staticmethod
    def _add_emails_to_list(
        client: Any, mailing_list: Any | None, list_name: str | None, emails: list[str]
    ) -> tuple[Any | None, dict[str, dict[str, Any]]]:
        """Add ``emails`` in Zoho's batches of 10, creating ``list_name`` first when ``mailing_list`` is None."""
        results: dict[str, dict[str, Any]] = {}
        remaining = list(emails)
        if remaining and mailing_list is None:
            # Zoho's addlistandcontacts endpoint requires an email and creates the
            # list with that seed contact, so seed it with the first address.
            seed, remaining = remaining[0], remaining[1:]
            try:
                mailing_list = client.lists.create(name=list_name.strip(), emails=[seed])
                results[seed] = {"status": "success", "message": "Added while creating the new Campaigns list"}
            except Exception as exc:
                logger.exception("Campaigns list creation failed for %s", list_name)
                return None, {email: {"status": "failed", "error": str(exc)} for email in emails}

        for start in range(0, len(remaining), BULK_EMAIL_BATCH):
            batch = remaining[start : start + BULK_EMAIL_BATCH]
            try:
                batch_results = client.lists.add_emails(mailing_list.listkey, batch)
                for email in batch:
                    results[email] = {"status": "success"}
                if batch_results:
                    results[batch[0]].update({"code": batch_results[0].code, "message": batch_results[0].message})
            except Exception as exc:
                logger.exception("Campaigns bulk add failed for list %s", mailing_list.listkey)
                for email in batch:
                    results[email] = {"status": "failed", "error": str(exc)}
        return mailing_list, results

    @staticmethod
    def _all_lists(client: Any) -> Iterable[Any]:
        from_index = 1
        while True:
            page = client.lists.all(from_index=from_index, range_=100)
            yield from page
            if len(page) < 100:
                return
            from_index += 100

    def _find_list(self, client: Any, list_key: str | None, list_name: str | None) -> Any | None:
        lists = list(self._all_lists(client))
        if list_key:
            existing = next((item for item in lists if item.listkey == list_key), None)
            if existing:
                return existing

        if list_name:
            normalized_name = list_name.strip().casefold()
            return next((item for item in lists if (item.listname or "").strip().casefold() == normalized_name), None)
        if self.settings.zoho_list_key:
            return next((item for item in lists if item.listkey == self.settings.zoho_list_key), None)
        return None

    @staticmethod
    def _prepare_record(record: Mapping[str, Any]) -> dict[str, Any]:
        """Build a CRM Contact from UI input or from a record returned by ``get_leads``."""
        email = str(record.get("email") or record.get("Email") or "").strip()
        # Zoho CRM requires Last_Name; most scraped leads have none, so fall
        # back to the email's local part (e.g. "hello" for hello@example.com).
        last_name = (
            _optional_text(record.get("last_name"))
            or _optional_text(record.get("Last_Name"))
            or _optional_text(email.partition("@")[0])
        )
        crm_record: dict[str, Any] = {
            "Last_Name": last_name,
            "Email": email,
        }
        first_name = _optional_text(record.get("first_name")) or _optional_text(record.get("First_Name"))
        if first_name:
            crm_record["First_Name"] = first_name
        skipped = NAME_KEYS | READ_ONLY_KEYS | CONTACT_UNWRITABLE_KEYS
        for key, value in record.items():
            if key not in skipped and value is not None:
                crm_record[CONTACT_WRITE_FIELDS.get(key, key)] = value
        error = None if email else "missing email"
        if email and not _looks_like_email(email):
            error = "invalid email address"
        if email and not crm_record["Last_Name"]:
            error = "missing last_name required by Zoho CRM"
        return {"email": email or None, "crm_record": crm_record, "error": error}

    @staticmethod
    def _upsert_contacts(
        client: Any,
        prepared: list[dict[str, Any]],
        outcomes: list[dict[str, Any]],
        indexes: list[int],
    ) -> None:
        """Upsert Contacts matched on Email so repeated writes update instead of duplicating."""
        for start in range(0, len(indexes), CRM_RECORD_BATCH_SIZE):
            batch_indexes = indexes[start : start + CRM_RECORD_BATCH_SIZE]
            batch = [prepared[index]["crm_record"] for index in batch_indexes]
            try:
                results = client.crm.upsert_records("Contacts", batch, duplicate_check_fields=["Email"])
                for index, result in zip(batch_indexes, results, strict=True):
                    outcomes[index]["contact"] = result
            except Exception as exc:
                logger.exception("Zoho CRM Contacts batch upsert failed")
                for index in batch_indexes:
                    outcomes[index]["contact"] = {"status": "failed", "error": str(exc)}


def _normalize_person(record: Mapping[str, Any], module: str, sources: Mapping[str, str]) -> dict[str, Any]:
    person: dict[str, Any] = {"id": record.get("id"), "Module": module}
    for key, source in sources.items():
        value = record.get(source)
        # Lookup fields such as Account_Name arrive as {"name": ..., "id": ...}.
        person[key] = value.get("name") if isinstance(value, Mapping) else value
    return person


def _created_sort_key(record: Mapping[str, Any], zone: tzinfo) -> datetime:
    try:
        created = datetime.fromisoformat(str(record.get("Created_Time")))
    except ValueError:
        return datetime.min.replace(tzinfo=zone)
    return created if created.tzinfo else created.replace(tzinfo=zone)


def _parse_datetime(value: str, zone: tzinfo, *, end_of_day: bool, name: str) -> datetime:
    """Parse ``YYYY-MM-DD`` (whole day in ``zone``) or an ISO datetime (naive values use ``zone``)."""
    text = (value or "").strip()
    try:
        day = date.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"{name} must be YYYY-MM-DD or an ISO 8601 datetime") from exc
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)
    return datetime.combine(day, time(23, 59, 59) if end_of_day else time(0, 0, 0), tzinfo=zone)


def _looks_like_email(value: str) -> bool:
    local, at, domain = value.partition("@")
    return bool(local and at and "." in domain and not any(char.isspace() for char in value))


def _optional_text(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def run() -> None:
    from .api import run_server

    run_server()
