import logging
from typing import List, Optional

from ibex_api.modules.lead_finder.config.settings import get_settings

_settings = get_settings()
logger = logging.getLogger("lead_sourcing.api")

# Stream logs to the console. In debug mode this also surfaces Agno's verbose
# per-agent tool-call/reasoning traces (see debug_mode in llm/router.py), otherwise
# only INFO-level pipeline progress and above is shown.
logging.basicConfig(
    level=logging.DEBUG if _settings.DEBUG_MODE else logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from ibex_api.modules.lead_finder.orchestration.lead_pipeline import run_sourcing_campaign_v2  # noqa: E402
from ibex_api.modules.lead_finder.jobs import SourcingJob, TooManyJobs, jobs  # noqa: E402
from ibex_api.modules.lead_finder.lead_hub import lead_hub_configured, send_to_lead_hub  # noqa: E402
from ibex_api.modules.lead_finder.schemas import (  # noqa: E402
    CampaignTarget,
    DiscoveryOptions,
    Lead,
    RunSummary,
    SourcingCampaignV2Response,
)

app = FastAPI(title="AI Lead Generation Pipeline")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def service_endpoint():
    return {
        "service": "AGFINTAX Lead Sourcing Backend",
        "status": "ready",
        "health": "/health",
        "docs": "/docs",
    }


@app.get("/health")
def health_endpoint():
    return {
        "status": "ok",
        "module": "lead-sourcing",
        "database_configured": lead_hub_configured(),
    }


class SourcingCampaignV2Request(BaseModel):
    campaign: CampaignTarget
    source_count: int = Field(default=100, ge=1, le=500)
    lead_count: int = Field(default=100, ge=1, le=100)
    discovery: DiscoveryOptions = Field(default_factory=DiscoveryOptions)
    persist_to_database: bool = True


def _validate_v2(payload: SourcingCampaignV2Request) -> None:
    if not payload.campaign.industries and not payload.campaign.subcategories:
        raise HTTPException(status_code=400, detail="At least one industry or subcategory is required")
    if not payload.campaign.state and not payload.campaign.cities_or_areas:
        raise HTTPException(status_code=400, detail="A state or city/area is required")


def _run_v2(payload: SourcingCampaignV2Request, job: Optional[SourcingJob] = None) -> SourcingCampaignV2Response:
    sources, leads, summary, discovery_metrics = run_sourcing_campaign_v2(
        payload.campaign,
        payload.source_count,
        payload.lead_count,
        payload.discovery,
        progress=job.on_progress if job else None,
        usage=job.usage if job else None,
        should_stop=job.should_stop if job else None,
    )
    if job:
        job.on_progress({"stage": "finishing"})
    summary.database_configured = lead_hub_configured()
    if payload.persist_to_database:
        try:
            saved, message = send_to_lead_hub(payload.campaign, leads, summary)
            summary.database_saved = saved
            summary.database_message = message
        except Exception as database_exc:
            logger.exception("V2 Lead Hub hand-off failed")
            summary.database_message = (
                "V2 discovery succeeded, but the Lead Hub hand-off failed: "
                f"{database_exc}. CSV export remains available."
            )
    logger.info(
        "v2_campaign_completed run_id=%s raw=%d unique=%d sources=%d leads=%d seconds=%.1f usage=%s",
        summary.run_id,
        discovery_metrics.raw_candidates,
        discovery_metrics.unique_candidates,
        len(sources),
        len(leads),
        summary.duration_seconds,
        summary.usage,
    )
    return SourcingCampaignV2Response(
        campaign=payload.campaign,
        discovery_metrics=discovery_metrics,
        lead_sources=sources,
        leads=leads,
        run_summary=summary,
    )


@app.post("/v2/run-sourcing-campaign", response_model=SourcingCampaignV2Response)
def run_sourcing_campaign_v2_endpoint(payload: SourcingCampaignV2Request):
    """Deterministic multi-provider discovery with visible funnel metrics."""
    _validate_v2(payload)
    try:
        return _run_v2(payload)
    except Exception as exc:
        logger.exception("v2_campaign_failed campaign_id=%s", payload.campaign.campaign_id)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/v2/sourcing-jobs", status_code=202)
def start_sourcing_job_endpoint(payload: SourcingCampaignV2Request):
    """Start a V2 run in the background; poll GET /v2/sourcing-jobs/{job_id}
    for its stage, live counts, leads so far, usage and finally the result
    (the same body /v2/run-sourcing-campaign returns)."""
    _validate_v2(payload)
    try:
        job = jobs.start(lambda job: _run_v2(payload, job))
    except TooManyJobs as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    logger.info("v2_job_started job_id=%s campaign_id=%s", job.job_id, payload.campaign.campaign_id)
    return {"job_id": job.job_id}


@app.get("/v2/sourcing-jobs/{job_id}")
def get_sourcing_job_endpoint(job_id: str):
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Sourcing run not found. It may have expired or the service restarted.")
    return job.view()


@app.post("/v2/sourcing-jobs/{job_id}/cancel", status_code=202)
def cancel_sourcing_job_endpoint(job_id: str):
    """Stop a running job. It ends within a few seconds with status
    "cancelled" and a result holding the leads qualified so far; no new
    searches or AI calls start after this."""
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Sourcing run not found. It may have expired or the service restarted.")
    if job.status == "running":
        job.stop_requested.set()
        logger.info("v2_job_stop_requested job_id=%s", job_id)
    return {"job_id": job_id, "status": job.status, "stop_requested": job.should_stop()}


class ExportToLeadHubRequest(BaseModel):
    campaign: CampaignTarget
    run_summary: RunSummary
    leads: List[Lead] = Field(min_length=1)


@app.post("/export-to-lead-hub")
def export_to_lead_hub_endpoint(payload: ExportToLeadHubRequest):
    """Send reviewed leads from a run to the Lead Hub (human-approved hand-off)."""
    if not lead_hub_configured():
        raise HTTPException(status_code=503, detail="LEAD_HUB_API_URL is not configured on the lead sourcing backend.")
    try:
        _, message = send_to_lead_hub(payload.campaign, payload.leads, payload.run_summary)
    except Exception as exc:
        logger.exception("lead_hub_export_failed run_id=%s", payload.run_summary.run_id)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.info("lead_hub_export run_id=%s leads=%d", payload.run_summary.run_id, len(payload.leads))
    return {"sent": len(payload.leads), "message": message}

