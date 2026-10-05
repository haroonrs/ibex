"""HTTP endpoints for the supported export-service operations."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ._zoho.exceptions import ZohoError
from .app import ZohoExportApp
from .config import ApiSettings

logger = logging.getLogger(__name__)


class ExportRequest(BaseModel):
    records: list[dict[str, Any]]
    list_key: str | None = None
    list_name: str | None = None


def create_app(service: ZohoExportApp | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        if service is None:
            # Load RDS and Zoho settings at startup so a misconfigured task fails
            # its deployment instead of the first user request.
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

    @application.get("/records")
    def fetch_records(
        start_date: date,
        end_date: date,
        app_service: ZohoExportApp = Depends(get_service),
    ) -> list[dict[str, Any]]:
        try:
            return jsonable_encoder(app_service.fetch_records(start_date, end_date))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.get("/zoho/lists")
    def fetch_campaign_lists(app_service: ZohoExportApp = Depends(get_service)) -> list[dict[str, str | None]]:
        return app_service.list_campaign_lists()

    @application.post("/zoho/export")
    def export_records(
        request: ExportRequest,
        app_service: ZohoExportApp = Depends(get_service),
    ) -> dict[str, Any]:
        try:
            results = app_service.export_records(
                request.records,
                list_key=request.list_key,
                list_name=request.list_name,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        succeeded = sum(result.get("status") != "failed" for result in results)
        return {"results": results, "total": len(results), "succeeded": succeeded, "failed": len(results) - succeeded}

    return application


app = create_app()


def run_server() -> None:
    uvicorn.run("zohoexport.api:app", host="0.0.0.0", port=8000)
