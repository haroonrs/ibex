"""Application workflow for fetching leads and exporting them to Zoho Campaigns."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
import re
from typing import Any, Protocol

import psycopg

from ._zoho.client import ZohoCampaignsClient
from ._zoho.lists import BULK_EMAIL_BATCH

from .config import AppSettings

logger = logging.getLogger(__name__)
_SQL_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class LeadSource(Protocol):
    def fetch_leads(self, start_date: date, end_date: date) -> Iterable[Mapping[str, Any]]: ...


class PostgresLeadSource:
    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings

    def fetch_leads(self, start_date: date, end_date: date) -> Iterable[Mapping[str, Any]]:
        with psycopg.connect(self.settings.postgres_dsn) as connection:
            with connection.cursor() as cursor:
                query = build_leads_query(self.settings.leads_timestamp_column)
                cursor.execute(query, (start_date, end_date + timedelta(days=1)))
                columns = [column.name for column in cursor.description]
                yield from (dict(zip(columns, row, strict=True)) for row in cursor)


def build_leads_query(timestamp_column: str) -> str:
    """Build a date-range query with a safe column identifier."""
    if not _SQL_IDENTIFIER.fullmatch(timestamp_column):
        raise ValueError("LEADS_TIMESTAMP_COLUMN must be a simple PostgreSQL column name")
    query = "SELECT email, first_name, last_name FROM leadsource.lead WHERE email IS NOT NULL"
    return query + f" AND {timestamp_column} >= %s AND {timestamp_column} < %s ORDER BY email"


class ZohoExportApp:
    """The sole application-level interface for reading records and exporting them to Zoho."""

    def __init__(self, settings: AppSettings | None = None, lead_source: LeadSource | None = None) -> None:
        self.settings = settings or AppSettings()
        self._lead_source = lead_source or PostgresLeadSource(self.settings)

    def fetch_records(self, start_date: date, end_date: date) -> list[dict[str, Any]]:
        if start_date > end_date:
            raise ValueError("start_date must be on or before end_date")
        return [dict(record) for record in self._lead_source.fetch_leads(start_date, end_date)]

    def list_campaign_lists(self) -> list[dict[str, str | None]]:
        with ZohoCampaignsClient() as client:
            return [
                {"list_id": mailing_list.listkey, "list_name": mailing_list.listname}
                for mailing_list in self._all_lists(client)
            ]

    def export_records(
        self,
        records: Iterable[Mapping[str, Any]],
        *,
        list_key: str | None = None,
        list_name: str | None = None,
    ) -> list[dict[str, Any]]:
        prepared = [self._prepare_record(record) for record in records]
        if not prepared:
            return []

        outcomes = [
            {
                "email": item["email"],
                "status": "failed" if item["error"] else "pending",
                "error": item["error"],
                "lead": {"status": "skipped"},
                "contact": {"status": "skipped"},
                "campaigns": {"status": "skipped"},
            }
            for item in prepared
        ]
        valid_indexes = [index for index, item in enumerate(prepared) if not item["error"]]
        if not valid_indexes:
            return outcomes

        with ZohoCampaignsClient() as client:
            mailing_list, created_list, seed_email = self._resolve_list(client, list_key, list_name, prepared)
            self._create_crm_records(client, "Leads", prepared, outcomes, valid_indexes)
            lead_successes = [index for index in valid_indexes if outcomes[index]["lead"]["status"] == "success"]
            self._create_crm_records(client, "Contacts", prepared, outcomes, lead_successes)

            contact_successes = [index for index in lead_successes if outcomes[index]["contact"]["status"] == "success"]
            campaign_indexes = [index for index in contact_successes if prepared[index]["email"] != seed_email]
            if created_list and seed_email is not None:
                seed_index = next(index for index, item in enumerate(prepared) if item["email"] == seed_email)
                if seed_index in contact_successes:
                    outcomes[seed_index]["campaigns"] = {
                        "status": "success",
                        "message": "Added while creating the new Campaigns list",
                    }

            emails = [prepared[index]["email"] for index in campaign_indexes]
            for start in range(0, len(emails), BULK_EMAIL_BATCH):
                batch = emails[start : start + BULK_EMAIL_BATCH]
                batch_indexes = campaign_indexes[start : start + BULK_EMAIL_BATCH]
                try:
                    results = client.lists.add_emails(mailing_list.listkey, batch)
                    for index in batch_indexes:
                        outcomes[index]["campaigns"] = {"status": "success"}
                    if results:
                        outcomes[batch_indexes[0]]["campaigns"].update(
                            {"code": results[0].code, "message": results[0].message}
                        )
                except Exception as exc:
                    logger.exception("Campaigns bulk add failed for list %s", mailing_list.listkey)
                    for index in batch_indexes:
                        outcomes[index]["campaigns"] = {"status": "failed", "error": str(exc)}

            for outcome in outcomes:
                stage_statuses = (outcome["lead"]["status"], outcome["contact"]["status"], outcome["campaigns"]["status"])
                if all(stage == "success" for stage in stage_statuses):
                    outcome["status"] = "success"
                elif outcome["status"] != "failed":
                    outcome["status"] = "failed"
            return outcomes

    @staticmethod
    def _all_lists(client: Any) -> Iterable[Any]:
        from_index = 1
        while True:
            page = client.lists.all(from_index=from_index, range_=100)
            yield from page
            if len(page) < 100:
                return
            from_index += 100

    def _resolve_list(
        self,
        client: Any,
        list_key: str | None,
        list_name: str | None,
        records: list[dict[str, Any]],
    ) -> tuple[Any, bool, str | None]:
        lists = list(self._all_lists(client))
        if list_key:
            existing = next((item for item in lists if item.listkey == list_key), None)
            if existing:
                return existing, False, None

        if list_name:
            normalized_name = list_name.strip().casefold()
            existing = next((item for item in lists if (item.listname or "").strip().casefold() == normalized_name), None)
            if existing:
                return existing, False, None
        elif self.settings.zoho_list_key:
            existing = next((item for item in lists if item.listkey == self.settings.zoho_list_key), None)
            if existing:
                return existing, False, None

        if not list_name or not list_name.strip():
            raise ValueError("A valid list_key or list_name is required")
        seed_email = next((record["email"] for record in records if record["email"] and not record["error"]), None)
        if not seed_email:
            raise ValueError("At least one record with an email is required to create a Campaigns list")
        # Zoho's addlistandcontacts endpoint requires an email and creates the list with that seed contact.
        created = client.lists.create(name=list_name.strip(), emails=[seed_email])
        return created, True, seed_email

    @staticmethod
    def _prepare_record(record: Mapping[str, Any]) -> dict[str, Any]:
        email = str(record.get("email") or "").strip()
        crm_record: dict[str, Any] = {
            "Last_Name": _optional_text(record.get("last_name")),
            "Email": email,
        }
        first_name = _optional_text(record.get("first_name"))
        if first_name:
            crm_record["First_Name"] = first_name
        for key, value in record.items():
            if key not in {"email", "first_name", "last_name"} and value is not None:
                crm_record[key] = value
        error = None if email else "missing email"
        if email and not crm_record["Last_Name"]:
            error = "missing last_name required by Zoho CRM"
        return {"email": email or None, "crm_record": crm_record, "error": error}

    @staticmethod
    def _create_crm_records(
        client: Any,
        module: str,
        prepared: list[dict[str, Any]],
        outcomes: list[dict[str, Any]],
        indexes: list[int],
    ) -> None:
        for start in range(0, len(indexes), 100):
            batch_indexes = indexes[start : start + 100]
            batch = [prepared[index]["crm_record"] for index in batch_indexes]
            try:
                results = client.crm.create_records(module, batch)
                for index, result in zip(batch_indexes, results, strict=True):
                    outcomes[index][module.lower()[:-1] if module == "Leads" else "contact"] = result
            except Exception as exc:
                logger.exception("Zoho CRM %s batch create failed", module)
                stage = "lead" if module == "Leads" else "contact"
                for index in batch_indexes:
                    outcomes[index][stage] = {"status": "failed", "error": str(exc)}


def _optional_text(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def run() -> None:
    from .api import run_server

    run_server()