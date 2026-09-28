"""HTTP service exposing the export as JSON for calling applications."""

from __future__ import annotations

import os
import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date as Date
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

from .client import BitrixClient
from .config import client_from_env, export_defaults, load_env
from .errors import BitrixAuthError, BitrixError
from .forms import list_forms
from .leads import DateField, FormField, MatchMode, export_leads

load_env()  # before any request, so EXPORT_API_KEY / CORS_ORIGINS apply from the first call

app = FastAPI(title="Bitrix Export API", version="0.1.0")

# Browser front ends on other origins need CORS. Comma-separated list, or * for any origin.
_cors_origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_methods=["GET"],
        allow_headers=["X-API-Key"],
    )

# One client per process so the access token is fetched once and reused across requests.
# Run a single worker: Bitrix rotates the refresh token, so parallel workers would race.
_client: BitrixClient | None = None
_client_lock = threading.Lock()


def get_client() -> BitrixClient:
    global _client
    with _client_lock:
        if _client is None:
            try:
                _client = client_from_env()
            except ValueError as e:
                raise HTTPException(500, str(e))
        return _client


def check_api_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
    """If EXPORT_API_KEY is set, callers must send it in the X-API-Key header."""
    expected = os.environ.get("EXPORT_API_KEY")
    if expected and not (x_api_key and secrets.compare_digest(x_api_key, expected)):
        raise HTTPException(401, "Invalid or missing X-API-Key")


@contextmanager
def bitrix_errors_as_502() -> Iterator[None]:
    try:
        yield
    except BitrixAuthError as e:
        raise HTTPException(502, {"oauth_error": e.code, "description": e.description})
    except BitrixError as e:
        raise HTTPException(502, {"bitrix_error": e.code, "description": e.description})


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/forms", dependencies=[Depends(check_api_key)])
def get_forms(
    client: Annotated[BitrixClient, Depends(get_client)],
    include_inactive: bool = False,
    include_callback: Annotated[bool, Query(description="Include auto-created phone callback forms")] = False,
) -> dict[str, Any]:
    """CRM web forms for a picker: ``items`` of ``{id, name, active, is_callback}``, sorted by name."""
    with bitrix_errors_as_502():
        forms = list_forms(client, include_inactive=include_inactive, include_callback=include_callback)
    return {"count": len(forms), "items": forms}


@app.get("/leads", dependencies=[Depends(check_api_key)])
def get_leads(
    client: Annotated[BitrixClient, Depends(get_client)],
    form_id: Annotated[int | None, Query(description="Web form id from /forms (exact match)")] = None,
    form_name: Annotated[str | None, Query(description="Form name; defaults to BITRIX_FORM_NAME")] = None,
    date: Annotated[Date | None, Query(description="Single day, YYYY-MM-DD; overrides the date range")] = None,
    date_from: Annotated[Date | None, Query(description="Defaults to BITRIX_DATE_FROM")] = None,
    date_to: Annotated[Date | None, Query(description="Inclusive; defaults to BITRIX_DATE_TO")] = None,
    date_field: DateField = "createdTime",
    form_field: FormField = "title",
    match: MatchMode = "contains",
    select: Annotated[str | None, Query(description="Comma-separated fields, or * for all")] = None,
    limit: Annotated[int | None, Query(ge=1)] = None,
    contact_details: Annotated[
        bool, Query(description="Add contact: {email, first_name, last_name, phone} to each lead")
    ] = False,
) -> dict[str, Any]:
    try:
        defaults = export_defaults()
    except ValueError as e:
        raise HTTPException(500, str(e))
    if form_id is None:
        form_name = form_name or defaults.form_name
    if date is None:
        date_from = date_from or defaults.date_from
        date_to = date_to or defaults.date_to
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, f"date_from ({date_from}) is after date_to ({date_to})")

    with bitrix_errors_as_502():
        return export_leads(
            client,
            form_id=form_id,
            form_name=form_name,
            date=date,
            date_from=date_from,
            date_to=date_to,
            date_field=date_field,
            form_field=form_field,
            match=match,
            select=[f.strip() for f in select.split(",") if f.strip()] if select else None,
            limit=limit,
            contact_details=contact_details,
        )
