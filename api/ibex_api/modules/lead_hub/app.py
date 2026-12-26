from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import Any, Literal, TypeVar

import psycopg
import psycopg.sql
from fastapi import FastAPI, HTTPException, Query
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from psycopg.types.json import Jsonb


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Which Postgres the Lead Hub reads and writes: AWS RDS (DATABASE_URL or the
    # DB_*/RDS_* fields) or Supabase (SUPABASE_DB_URL). Only one is used at a time.
    lead_hub_database: Literal["aws", "supabase"] = "aws"

    database_url: str | None = None
    db_host: str | None = Field(
        default=None, validation_alias=AliasChoices("DB_HOST", "RDS_HOST")
    )
    db_port: int = Field(
        default=5432, validation_alias=AliasChoices("DB_PORT", "RDS_PORT")
    )
    db_name: str | None = Field(
        default=None, validation_alias=AliasChoices("DB_NAME", "RDS_DATABASE")
    )
    db_user: str | None = Field(
        default=None, validation_alias=AliasChoices("DB_USER", "RDS_USER")
    )
    db_password: str | None = Field(
        default=None, validation_alias=AliasChoices("DB_PASSWORD", "RDS_PASSWORD")
    )
    db_sslmode: str = Field(
        default="require", validation_alias=AliasChoices("DB_SSLMODE", "RDS_SSLMODE")
    )
    db_schema: str = Field(
        default="leadsource",
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        validation_alias=AliasChoices("DB_SCHEMA", "RDS_SCHEMA"),
    )

    # Supabase: the connection string from the project's "Connect" panel. Use the
    # session pooler (port 5432) unless the server has IPv6; the direct host is
    # IPv6-only. The transaction pooler (6543) works too: prepared statements are
    # turned off for Supabase.
    supabase_db_url: str | None = None
    supabase_db_sslmode: str = "require"

    def connection_string(self) -> str:
        if self.lead_hub_database == "supabase":
            if not self.supabase_db_url:
                raise ValueError("Missing database configuration: SUPABASE_DB_URL")
            # No startup options: Supabase's pooler doesn't reliably pass them on,
            # so connect() sets the search path per transaction instead.
            return psycopg.conninfo.make_conninfo(
                self.supabase_db_url, sslmode=self.supabase_db_sslmode
            )
        # The lead tables live in db_schema; public stays on the path for extension
        # types such as citext.
        options = f"-c search_path={self.db_schema},public"
        if self.database_url:
            return psycopg.conninfo.make_conninfo(
                self.database_url, sslmode=self.db_sslmode, options=options
            )
        missing = [
            name
            for name, value in (
                ("DB_HOST", self.db_host),
                ("DB_NAME", self.db_name),
                ("DB_USER", self.db_user),
                ("DB_PASSWORD", self.db_password),
            )
            if not value
        ]
        if missing:
            raise ValueError(f"Missing database configuration: {', '.join(missing)}")
        return psycopg.conninfo.make_conninfo(
            host=self.db_host,
            port=self.db_port,
            dbname=self.db_name,
            user=self.db_user,
            password=self.db_password,
            sslmode=self.db_sslmode,
            options=options,
        )


MAX_BATCH_SIZE = 1000
T = TypeVar("T")

logger = logging.getLogger(__name__)


def connect(settings: Settings | None = None) -> psycopg.Connection:
    """A connection to the selected Lead Hub database (LEAD_HUB_DATABASE)."""
    settings = settings or Settings()
    try:
        conninfo = settings.connection_string()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if settings.lead_hub_database != "supabase":
        return psycopg.connect(conninfo, connect_timeout=10)
    # Supabase's poolers don't keep prepared statements between clients.
    connection = psycopg.connect(conninfo, prepare_threshold=None, connect_timeout=10)
    # Each request is one transaction, so SET LOCAL covers all of it and never
    # leaks to other clients of the pooler. Supabase keeps extensions such as
    # citext in the "extensions" schema.
    connection.execute(
        psycopg.sql.SQL("SET LOCAL search_path TO {}, public, extensions").format(
            psycopg.sql.Identifier(settings.db_schema)
        )
    )
    return connection

app = FastAPI(title="Lead Hub API", version="1.0.0")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/database")
def database() -> dict[str, Any]:
    """Which database the Lead Hub uses, and whether it answers. Never shows credentials."""
    settings = Settings()
    result: dict[str, Any] = {
        "database": settings.lead_hub_database,
        "schema": settings.db_schema,
        "reachable": False,
        "error": None,
    }
    try:
        with connect(settings) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM lead_source")
            cursor.fetchone()
        result["reachable"] = True
    except HTTPException as exc:
        result["error"] = exc.detail
    except psycopg.Error as exc:
        # psycopg messages can name the host, so the details go to the log only.
        logger.warning("Lead Hub database check failed: %s", exc)
        result["error"] = f"{type(exc).__name__}: could not query the database (details in the API log)"
    return result


@app.get("/leads")
def read_leads(
    from_date: date = Query(alias="from"),
    to_date: date = Query(alias="to"),
) -> list[dict[str, Any]]:
    if to_date < from_date:
        raise HTTPException(status_code=422, detail="to must be on or after from")

    query = """
        SELECT to_jsonb(v)
        FROM v_campaign_contact AS v
        WHERE v.ingested_at >= (%s::date AT TIME ZONE 'UTC')
          AND v.ingested_at < ((%s::date + 1) AT TIME ZONE 'UTC')
        ORDER BY v.ingested_at DESC, v.lead_id DESC
    """

    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, (from_date, to_date))
            rows = cursor.fetchall()

    return [row[0] for row in rows]


def _pick(payload: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in payload:
            return payload[name]
    return default


def _required(payload: dict[str, Any], *names: str) -> Any:
    value = _pick(payload, *names)
    if value is None or value == "":
        raise HTTPException(status_code=422, detail=f"Missing required field: {names[0]}")
    return value


def _required_int(payload: dict[str, Any], *names: str) -> int:
    value = _required(payload, *names)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"{names[0]} must be an integer") from exc


def _source_id(cursor: Any, source_code: str) -> int:
    cursor.execute(
        "SELECT lead_source_id FROM lead_source WHERE code = %s AND is_active",
        (source_code,),
    )
    row = cursor.fetchone()
    if row is None:
        raise HTTPException(
            status_code=500, detail=f"Lead source is not configured: {source_code}"
        )
    return row[0]


def _parse_datetime(value: Any, field_name: str) -> datetime:
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid datetime: {field_name}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _company_id(
    cursor: Any, company: dict[str, Any], company_name: str | None = None
) -> int:
    columns = (
        "legal_name", "company_type", "industry", "category", "subcategory",
        "description", "website", "domain", "phone", "email", "address", "city",
        "state", "postal_code", "country", "latitude", "longitude",
        "employee_count", "employee_range", "revenue_range", "year_founded", "rating",
        "review_count", "google_place_id",
    )
    values = [company.get(column) for column in columns]
    values[0] = values[0] or company_name or company.get("company_name")
    placeholders = ", ".join(["%s"] * len(columns))
    column_sql = ", ".join(columns)
    cursor.execute(
        f"INSERT INTO web_scraping_company ({column_sql}) VALUES ({placeholders}) "
        "ON CONFLICT DO NOTHING RETURNING company_id",
        values,
    )
    row = cursor.fetchone()
    if row is not None:
        return row[0]

    domain = company.get("domain")
    place_id = company.get("google_place_id")
    cursor.execute(
        """
        SELECT company_id FROM web_scraping_company
        WHERE (%s::text IS NOT NULL AND google_place_id = %s::text)
           OR (%s::text IS NOT NULL AND lower(domain) = lower(%s::text))
        LIMIT 1
        """,
        (place_id, place_id, domain, domain),
    )
    row = cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=409, detail="Company conflicts with an existing record")
    return row[0]


def _records(
    payload: dict[str, Any] | list[dict[str, Any]],
    parse: Callable[[dict[str, Any]], T],
) -> tuple[list[T], bool]:
    """Parse a single record or a batch; returns the parsed records and whether it was a batch."""
    if isinstance(payload, dict):
        return [parse(payload)], False
    if not payload:
        raise HTTPException(status_code=422, detail="Request body must contain at least one record")
    if len(payload) > MAX_BATCH_SIZE:
        raise HTTPException(
            status_code=413, detail=f"A request may contain at most {MAX_BATCH_SIZE} records"
        )
    parsed: list[T] = []
    for index, record in enumerate(payload):
        try:
            parsed.append(parse(record))
        except HTTPException as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"[{index}]: {exc.detail}") from exc
    return parsed, True


def _insert_many(cursor: Any, query: str, rows: list[tuple[Any, ...]]) -> list[int]:
    """Run a batched INSERT ... RETURNING and collect the returned id of every row."""
    cursor.executemany(query, rows, returning=True)
    return [result.fetchone()[0] for result in cursor.results()]


WEB_SCRAPING_LEAD_UPSERT = """
    INSERT INTO web_scraping_lead (
        lead_source_id, company_id, lead_type, source_site, first_name,
        last_name, company_name, email, phone, job_title, country, status,
        owner, raw_payload
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (email) WHERE email IS NOT NULL DO UPDATE SET
        lead_source_id = EXCLUDED.lead_source_id,
        company_id = EXCLUDED.company_id,
        lead_type = EXCLUDED.lead_type,
        source_site = EXCLUDED.source_site,
        first_name = EXCLUDED.first_name,
        last_name = EXCLUDED.last_name,
        company_name = EXCLUDED.company_name,
        phone = EXCLUDED.phone,
        job_title = EXCLUDED.job_title,
        country = EXCLUDED.country,
        status = EXCLUDED.status,
        owner = EXCLUDED.owner,
        raw_payload = EXCLUDED.raw_payload
    RETURNING lead_id
"""


def _parse_web_scraping_lead(
    payload: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None, tuple[Any, ...]]:
    lead_type = str(_pick(payload, "lead_type", "leadType", default="individual")).lower()
    if lead_type not in {"individual", "company"}:
        raise HTTPException(status_code=422, detail="lead_type must be individual or company")
    company = _pick(payload, "company", "company_details", "companyDetails", default=payload)
    if not isinstance(company, dict):
        raise HTTPException(status_code=422, detail="company details must be a JSON object")
    company_name = _pick(payload, "company_name", "companyName") or _pick(
        company, "company_name", "companyName", "legal_name"
    )
    values = (
        lead_type,
        _pick(payload, "source_site", "lead_source"),
        _pick(payload, "first_name", "firstName"),
        _pick(payload, "last_name", "lastName"),
        company_name,
        _pick(payload, "email"),
        _pick(payload, "phone"),
        _pick(payload, "job_title", "jobTitle"),
        _pick(payload, "country"),
        _pick(payload, "status", default="new"),
        _pick(payload, "owner"),
        Jsonb(payload),
    )
    return (company if lead_type == "company" else None), company_name, values


@app.post("/webScrapingLeads", status_code=201)
def create_web_scraping_leads(
    payload: dict[str, Any] | list[dict[str, Any]],
) -> dict[str, int | None] | list[dict[str, int | None]]:
    leads, is_batch = _records(payload, _parse_web_scraping_lead)

    with connect() as connection:
        with connection.cursor() as cursor:
            source_id = _source_id(cursor, "WEB_SCRAPING")
            rows = []
            for company, company_name, values in leads:
                company_id = (
                    _company_id(cursor, company, company_name) if company is not None else None
                )
                rows.append((source_id, company_id, *values))
            lead_ids = _insert_many(cursor, WEB_SCRAPING_LEAD_UPSERT, rows)

    results = [
        {"lead_id": lead_id, "company_id": row[1]} for lead_id, row in zip(lead_ids, rows)
    ]
    return results if is_batch else results[0]


BITRIX_LEAD_UPSERT = """
    INSERT INTO bitrix_lead (
        lead_source_id, bitrix_lead_id, created_time, assigned_by_id,
        stage_id, opportunity, source_id, source_description, title, name,
        last_name, webform_id, is_manual_opportunity, category,
        category_type, email, phone, raw_payload
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (bitrix_lead_id) DO UPDATE SET
        lead_source_id = EXCLUDED.lead_source_id,
        created_time = EXCLUDED.created_time,
        assigned_by_id = EXCLUDED.assigned_by_id,
        stage_id = EXCLUDED.stage_id,
        opportunity = EXCLUDED.opportunity,
        source_id = EXCLUDED.source_id,
        source_description = EXCLUDED.source_description,
        title = EXCLUDED.title,
        name = EXCLUDED.name,
        last_name = EXCLUDED.last_name,
        webform_id = EXCLUDED.webform_id,
        is_manual_opportunity = EXCLUDED.is_manual_opportunity,
        category = EXCLUDED.category,
        category_type = EXCLUDED.category_type,
        email = EXCLUDED.email,
        phone = EXCLUDED.phone,
        raw_payload = EXCLUDED.raw_payload
    RETURNING lead_id
"""


def _parse_bitrix_lead(payload: dict[str, Any]) -> tuple[Any, ...]:
    bitrix_id = _required_int(payload, "id", "bitrix_lead_id")
    created_time = _parse_datetime(
        _required(payload, "createdTime", "created_time"), "createdTime"
    )
    manual_value = _pick(payload, "isManualOpportunity", "is_manual_opportunity")
    if isinstance(manual_value, str):
        normalized = manual_value.strip().upper()
        if normalized not in {"Y", "N", "TRUE", "FALSE"}:
            raise HTTPException(status_code=422, detail="isManualOpportunity must be Y or N")
        manual_value = normalized in {"Y", "TRUE"}
    elif manual_value is not None and not isinstance(manual_value, bool):
        raise HTTPException(status_code=422, detail="isManualOpportunity must be a boolean or Y/N")
    return (
        bitrix_id,
        created_time,
        _pick(payload, "assignedById", "assigned_by_id"),
        _pick(payload, "stageId", "stage_id"),
        _pick(payload, "opportunity"),
        _pick(payload, "sourceId", "source_id"),
        _pick(payload, "sourceDescription", "source_description"),
        _pick(payload, "title"),
        _pick(payload, "name"),
        _pick(payload, "lastName", "last_name"),
        _pick(payload, "webformId", "webform_id"),
        manual_value,
        _pick(payload, "category"),
        _pick(payload, "categoryType", "category_type"),
        _pick(payload, "email"),
        _pick(payload, "phone"),
        Jsonb(payload),
    )


@app.post("/bitrixLeads", status_code=201)
def create_bitrix_leads(
    payload: dict[str, Any] | list[dict[str, Any]],
) -> dict[str, int] | list[dict[str, int]]:
    leads, is_batch = _records(payload, _parse_bitrix_lead)

    with connect() as connection:
        with connection.cursor() as cursor:
            source_id = _source_id(cursor, "BITRIX24")
            lead_ids = _insert_many(
                cursor, BITRIX_LEAD_UPSERT, [(source_id, *values) for values in leads]
            )

    results = [
        {"lead_id": lead_id, "bitrix_lead_id": values[0]}
        for lead_id, values in zip(lead_ids, leads)
    ]
    return results if is_batch else results[0]


ZOOM_WEBINAR_UPSERT = """
    INSERT INTO zoom_webinar (
        webinar_id, occurrence_id, webinar_uuid, topic, start_time,
        duration_minutes, timezone, host_email
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (webinar_id, occurrence_id) DO UPDATE SET
        webinar_uuid = EXCLUDED.webinar_uuid,
        topic = EXCLUDED.topic,
        start_time = EXCLUDED.start_time,
        duration_minutes = EXCLUDED.duration_minutes,
        timezone = EXCLUDED.timezone,
        host_email = EXCLUDED.host_email
    RETURNING webinar_pk
"""

ZOOM_REGISTRANT_UPSERT = """
    INSERT INTO zoom_webinar_registrant (
        lead_source_id, webinar_pk, registrant_id, email, first_name,
        last_name, address, city, state, zip, country, phone, industry,
        org, job_title, purchasing_time_frame, role_in_purchase_process,
        no_of_employees, comments, custom_questions, language, status,
        registered_at, join_url, raw_payload
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (webinar_pk, registrant_id) DO UPDATE SET
        lead_source_id = EXCLUDED.lead_source_id,
        email = EXCLUDED.email,
        first_name = EXCLUDED.first_name,
        last_name = EXCLUDED.last_name,
        address = EXCLUDED.address,
        city = EXCLUDED.city,
        state = EXCLUDED.state,
        zip = EXCLUDED.zip,
        country = EXCLUDED.country,
        phone = EXCLUDED.phone,
        industry = EXCLUDED.industry,
        org = EXCLUDED.org,
        job_title = EXCLUDED.job_title,
        purchasing_time_frame = EXCLUDED.purchasing_time_frame,
        role_in_purchase_process = EXCLUDED.role_in_purchase_process,
        no_of_employees = EXCLUDED.no_of_employees,
        comments = EXCLUDED.comments,
        custom_questions = EXCLUDED.custom_questions,
        language = EXCLUDED.language,
        status = EXCLUDED.status,
        registered_at = EXCLUDED.registered_at,
        join_url = EXCLUDED.join_url,
        raw_payload = EXCLUDED.raw_payload
    RETURNING lead_id
"""


def _parse_zoom_registrant(registrant: Any) -> tuple[Any, ...]:
    if not isinstance(registrant, dict):
        raise HTTPException(status_code=422, detail="Each registrant must be an object")
    custom_questions = _pick(
        registrant, "custom_questions", "customQuestions", "questions", default=[]
    )
    if not isinstance(custom_questions, list):
        raise HTTPException(status_code=422, detail="custom_questions must be an array")
    registered_at = _pick(registrant, "registered_at", "create_time", "createTime")
    return (
        str(_required(registrant, "registrant_id", "registrantId", "id")),
        _required(registrant, "email"),
        _pick(registrant, "first_name", "firstName"),
        _pick(registrant, "last_name", "lastName"),
        _pick(registrant, "address"),
        _pick(registrant, "city"),
        _pick(registrant, "state"),
        _pick(registrant, "zip", "postal_code"),
        _pick(registrant, "country"),
        _pick(registrant, "phone"),
        _pick(registrant, "industry"),
        _pick(registrant, "org", "organization"),
        _pick(registrant, "job_title", "jobTitle"),
        _pick(registrant, "purchasing_time_frame", "purchasingTimeFrame"),
        _pick(registrant, "role_in_purchase_process", "roleInPurchaseProcess"),
        _pick(registrant, "no_of_employees", "noOfEmployees"),
        _pick(registrant, "comments"),
        Jsonb(custom_questions),
        _pick(registrant, "language"),
        _pick(registrant, "status"),
        _parse_datetime(registered_at, "create_time") if registered_at else None,
        _pick(registrant, "join_url", "joinUrl"),
        Jsonb(registrant),
    )


def _parse_zoom_webinar(
    payload: dict[str, Any],
) -> tuple[tuple[Any, ...], list[tuple[Any, ...]]]:
    webinar = _pick(payload, "webinar", default=payload)
    registrants = _pick(payload, "registrants", "participants")
    if not isinstance(webinar, dict):
        raise HTTPException(status_code=422, detail="webinar must be a JSON object")
    if not isinstance(registrants, list):
        raise HTTPException(status_code=422, detail="registrants must be a JSON array")

    webinar_values = (
        _required_int(webinar, "webinar_id", "webinarId", "id"),
        str(_pick(webinar, "occurrence_id", "occurrenceId", default="")),
        _pick(webinar, "webinar_uuid", "uuid"),
        _pick(webinar, "topic"),
        _parse_datetime(webinar["start_time"], "start_time")
        if webinar.get("start_time") else None,
        _pick(webinar, "duration_minutes", "duration"),
        _pick(webinar, "timezone"),
        _pick(webinar, "host_email", "hostEmail"),
    )
    registrant_values = []
    for index, registrant in enumerate(registrants):
        try:
            registrant_values.append(_parse_zoom_registrant(registrant))
        except HTTPException as exc:
            raise HTTPException(
                status_code=exc.status_code, detail=f"registrants[{index}]: {exc.detail}"
            ) from exc
    return webinar_values, registrant_values


@app.post("/zoomWebinarLeads", status_code=201)
def create_zoom_webinar_leads(
    payload: dict[str, Any] | list[dict[str, Any]],
) -> dict[str, Any] | list[dict[str, Any]]:
    webinars, is_batch = _records(payload, _parse_zoom_webinar)

    results = []
    with connect() as connection:
        with connection.cursor() as cursor:
            source_id = _source_id(cursor, "ZOOM_WEBINAR")
            for webinar_values, registrant_values in webinars:
                cursor.execute(ZOOM_WEBINAR_UPSERT, webinar_values)
                webinar_pk = cursor.fetchone()[0]
                lead_ids = (
                    _insert_many(
                        cursor,
                        ZOOM_REGISTRANT_UPSERT,
                        [(source_id, webinar_pk, *values) for values in registrant_values],
                    )
                    if registrant_values else []
                )
                results.append({"webinar_pk": webinar_pk, "lead_ids": lead_ids})
    return results if is_batch else results[0]


APOLLO_ORIGINS = {"search", "saved_contact"}

APOLLO_LEAD_UPSERT = """
    INSERT INTO apollo_lead (
        lead_source_id, origin, apollo_person_id, apollo_contact_id, first_name,
        last_name, email, email_status, phone, job_title, seniority, linkedin_url,
        company_name, company_domain, industry, city, state, country, raw_payload
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (email) DO UPDATE SET
        lead_source_id = EXCLUDED.lead_source_id,
        origin = EXCLUDED.origin,
        apollo_person_id = COALESCE(EXCLUDED.apollo_person_id, apollo_lead.apollo_person_id),
        apollo_contact_id = COALESCE(EXCLUDED.apollo_contact_id, apollo_lead.apollo_contact_id),
        first_name = EXCLUDED.first_name,
        last_name = EXCLUDED.last_name,
        email_status = EXCLUDED.email_status,
        phone = COALESCE(EXCLUDED.phone, apollo_lead.phone),
        job_title = EXCLUDED.job_title,
        seniority = EXCLUDED.seniority,
        linkedin_url = EXCLUDED.linkedin_url,
        company_name = EXCLUDED.company_name,
        company_domain = EXCLUDED.company_domain,
        industry = EXCLUDED.industry,
        city = EXCLUDED.city,
        state = EXCLUDED.state,
        country = EXCLUDED.country,
        raw_payload = EXCLUDED.raw_payload
    RETURNING lead_id
"""


def _parse_apollo_lead(record: Any) -> tuple[Any, ...]:
    if not isinstance(record, dict):
        raise HTTPException(status_code=422, detail="Each record must be an object")
    email = _clean(_pick(record, "email"))
    if email is None:
        raise HTTPException(status_code=422, detail="Missing required field: email")
    if "@" not in email:
        raise HTTPException(status_code=422, detail="email is not a valid email address")
    origin = _clean(_pick(record, "origin", default="search"))
    if origin not in APOLLO_ORIGINS:
        raise HTTPException(status_code=422, detail="origin must be search or saved_contact")
    field = lambda name: _clean(_pick(record, name, _camel(name)))  # noqa: E731
    return (
        origin,
        field("apollo_person_id"),
        field("apollo_contact_id"),
        field("first_name"),
        field("last_name"),
        email,
        field("email_status"),
        field("phone"),
        field("job_title"),
        field("seniority"),
        field("linkedin_url"),
        field("company_name"),
        field("company_domain"),
        field("industry"),
        field("city"),
        field("state"),
        field("country"),
        Jsonb(record),
    )


@app.post("/apolloLeads", status_code=201)
def create_apollo_leads(
    payload: dict[str, Any] | list[dict[str, Any]],
) -> dict[str, Any] | list[dict[str, Any]]:
    """People found in Apollo.io or saved there, upserted by email."""
    leads, is_batch = _records(payload, _parse_apollo_lead)

    with connect() as connection:
        with connection.cursor() as cursor:
            source_id = _source_id(cursor, "APOLLO")
            lead_ids = _insert_many(
                cursor, APOLLO_LEAD_UPSERT, [(source_id, *values) for values in leads]
            )

    results = [
        {"lead_id": lead_id, "email": values[5]} for lead_id, values in zip(lead_ids, leads)
    ]
    return results if is_batch else results[0]


# Columns of the lead upload template (samples/lead-upload-template.csv).
FILE_UPLOAD_FIELDS = (
    "first_name", "last_name", "email", "phone", "address_line1", "address_line2",
    "city", "state", "country", "zip_code", "company_name", "job_title",
)

FILE_UPLOAD_BATCH_INSERT = """
    INSERT INTO file_upload_batch (file_name, uploaded_by, row_count)
    VALUES (%s, %s, %s)
    RETURNING upload_id
"""

FILE_UPLOAD_LEAD_UPSERT = """
    INSERT INTO file_upload_lead (
        lead_source_id, upload_id, first_name, last_name, email, phone,
        address_line1, address_line2, city, state, country, zip_code,
        company_name, job_title, raw_payload
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (email) DO UPDATE SET
        lead_source_id = EXCLUDED.lead_source_id,
        upload_id = EXCLUDED.upload_id,
        first_name = EXCLUDED.first_name,
        last_name = EXCLUDED.last_name,
        phone = EXCLUDED.phone,
        address_line1 = EXCLUDED.address_line1,
        address_line2 = EXCLUDED.address_line2,
        city = EXCLUDED.city,
        state = EXCLUDED.state,
        country = EXCLUDED.country,
        zip_code = EXCLUDED.zip_code,
        company_name = EXCLUDED.company_name,
        job_title = EXCLUDED.job_title,
        raw_payload = EXCLUDED.raw_payload
    RETURNING lead_id
"""


def _camel(name: str) -> str:
    first, *rest = name.split("_")
    return first + "".join(part.capitalize() for part in rest)


def _clean(value: Any) -> str | None:
    """Trim spreadsheet values; blank cells become NULL."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_file_upload_lead(record: Any) -> tuple[Any, ...]:
    if not isinstance(record, dict):
        raise HTTPException(status_code=422, detail="Each record must be an object")
    values = {name: _clean(_pick(record, name, _camel(name))) for name in FILE_UPLOAD_FIELDS}
    email = values["email"]
    if email is None:
        raise HTTPException(status_code=422, detail="Missing required field: email")
    if "@" not in email:
        raise HTTPException(status_code=422, detail="email is not a valid email address")
    return (*values.values(), Jsonb(record))


@app.post("/fileUploadLeads", status_code=201)
def create_file_upload_leads(payload: dict[str, Any]) -> dict[str, Any]:
    """Rows of an uploaded lead file, parsed by the frontend and sent as JSON."""
    records = _pick(payload, "records", "leads")
    if not isinstance(records, list):
        raise HTTPException(status_code=422, detail="records must be a JSON array")
    if not records:
        raise HTTPException(status_code=422, detail="records must contain at least one record")
    if len(records) > MAX_BATCH_SIZE:
        raise HTTPException(
            status_code=413, detail=f"An upload may contain at most {MAX_BATCH_SIZE} records"
        )
    leads = []
    for index, record in enumerate(records):
        try:
            leads.append(_parse_file_upload_lead(record))
        except HTTPException as exc:
            raise HTTPException(
                status_code=exc.status_code, detail=f"records[{index}]: {exc.detail}"
            ) from exc

    with connect() as connection:
        with connection.cursor() as cursor:
            source_id = _source_id(cursor, "FILE_UPLOAD")
            cursor.execute(
                FILE_UPLOAD_BATCH_INSERT,
                (
                    _clean(_pick(payload, "file_name", "fileName")),
                    _clean(_pick(payload, "uploaded_by", "uploadedBy")),
                    len(leads),
                ),
            )
            upload_id = cursor.fetchone()[0]
            lead_ids = _insert_many(
                cursor,
                FILE_UPLOAD_LEAD_UPSERT,
                [(source_id, upload_id, *values) for values in leads],
            )
    return {"upload_id": upload_id, "row_count": len(leads), "lead_ids": lead_ids}
