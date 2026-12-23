"""HTTP endpoints for Zoho CRM, Campaigns list, and email campaign operations."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ._zoho.exceptions import ZohoError
from ._zoho.models import CampaignStatusFilter
from .app import ZohoExportApp
from .config import ApiSettings

logger = logging.getLogger(__name__)


class ContactsRequest(BaseModel):
    records: list[dict[str, Any]]


class ListMembersRequest(BaseModel):
    emails: list[str]
    list_key: str | None = None
    list_name: str | None = None


class CreateCampaignRequest(BaseModel):
    campaign_name: str
    subject: str
    from_email: str
    from_name: str | None = None
    list_keys: list[str]
    content_url: str = Field(description="Public http(s) URL serving the email HTML")


class SendCampaignRequest(BaseModel):
    schedule_at: str | None = Field(None, description="Local YYYY-MM-DDTHH:MM in 5-minute steps; omit to send now")
    timezone: str | None = Field(None, description="IANA zone for schedule_at; defaults to CRM_TIMEZONE")


def create_app(service: ZohoExportApp | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        if service is None:
            # Validate Zoho settings at startup instead of on the first request.
            created = ZohoExportApp()
            created.zoho
            application.state.zoho_export_service = created
        try:
            yield
        finally:
            if service is None:
                application.state.zoho_export_service.close()

    application = FastAPI(title="Zoho Export Service", lifespan=lifespan)
    origins = os.getenv("CORS_ORIGINS") or ApiSettings().cors_origins
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[origin.strip() for origin in origins.split(",") if origin.strip()],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )

    @application.exception_handler(ZohoError)
    async def zoho_error(request: Request, exc: ZohoError) -> JSONResponse:
        logger.error("Zoho request failed on %s: %s", request.url.path, exc)
        return JSONResponse(status_code=502, content={"detail": f"Zoho request failed: {exc}"})

    def get_service() -> ZohoExportApp:
        if service is not None:
            return service
        if not hasattr(application.state, "zoho_export_service"):
            application.state.zoho_export_service = ZohoExportApp()
        return application.state.zoho_export_service

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/zoho/crm/v8/Leads")
    def get_leads(
        created_from: str = Query(..., description="YYYY-MM-DD or ISO 8601 datetime, inclusive"),
        created_to: str = Query(..., description="YYYY-MM-DD or ISO 8601 datetime, inclusive"),
        app_service: ZohoExportApp = Depends(get_service),
    ) -> dict[str, Any]:
        try:
            return app_service.get_leads(created_from=created_from, created_to=created_to)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.get("/zoho/lists")
    def fetch_campaign_lists(app_service: ZohoExportApp = Depends(get_service)) -> list[dict[str, str | None]]:
        return app_service.list_campaign_lists()

    @application.post("/zoho/crm/contacts")
    def upsert_contacts(
        request: ContactsRequest,
        app_service: ZohoExportApp = Depends(get_service),
    ) -> dict[str, Any]:
        try:
            return _summarize(app_service.upsert_contacts(request.records))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.post("/zoho/lists/members")
    def add_list_members(
        request: ListMembersRequest,
        app_service: ZohoExportApp = Depends(get_service),
    ) -> dict[str, Any]:
        try:
            return app_service.add_to_list(request.emails, list_key=request.list_key, list_name=request.list_name)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.get("/zoho/campaigns")
    def list_campaigns(
        status: CampaignStatusFilter = CampaignStatusFilter.ALL,
        from_index: int = Query(1, ge=1),
        range_: int = Query(20, ge=1, le=100, alias="range"),
        app_service: ZohoExportApp = Depends(get_service),
    ) -> list[dict[str, Any]]:
        return app_service.list_campaigns(status=status, from_index=from_index, range_=range_)

    @application.post("/zoho/campaigns")
    def create_campaign(
        request: CreateCampaignRequest,
        app_service: ZohoExportApp = Depends(get_service),
    ) -> dict[str, Any]:
        try:
            return app_service.create_campaign(**request.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.get("/zoho/campaigns/{campaign_key}")
    def campaign_details(campaign_key: str, app_service: ZohoExportApp = Depends(get_service)) -> dict[str, Any]:
        return app_service.campaign_details(campaign_key)

    @application.post("/zoho/campaigns/{campaign_key}/send")
    def send_campaign(
        campaign_key: str,
        request: SendCampaignRequest | None = None,
        app_service: ZohoExportApp = Depends(get_service),
    ) -> dict[str, Any]:
        request = request or SendCampaignRequest()
        try:
            return app_service.send_campaign(campaign_key, schedule_at=request.schedule_at, timezone=request.timezone)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return application


def _summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    succeeded = sum(result.get("status") != "failed" for result in results)
    return {"results": results, "total": len(results), "succeeded": succeeded, "failed": len(results) - succeeded}


app = create_app()


def run_server() -> None:
    uvicorn.run("zohoexport.api:app", host="0.0.0.0", port=8000)
