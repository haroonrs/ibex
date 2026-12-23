"""Hand-off of sourcing results to the Lead Hub REST API (``leadhubexport``).

The Lead Hub owns the database; this service never writes to it directly.
Each run's leads are sent as one bulk ``POST /webScrapingLeads`` request.
"""

from typing import Any, Optional, Sequence
from urllib.parse import urlparse

import requests

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.schemas import CampaignTarget, Lead, RunSummary

# Shared directory/listing sites are not a company's own domain, so they must
# not be used to match leads to companies in the Lead Hub.
SHARED_DIRECTORY_DOMAINS = {
    "yellowpages.com",
    "sulekha.com",
    "google.com",
    "maps.google.com",
}
# The Lead Hub rejects requests with more records than this (HTTP 413).
MAX_BATCH_SIZE = 1000


def lead_hub_configured() -> bool:
    return bool(get_settings().LEAD_HUB_API_URL)


def _domain(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    parsed = urlparse(url if "://" in url else f"https://{url}")
    domain = parsed.netloc.lower().removeprefix("www.") or None
    return None if domain in SHARED_DIRECTORY_DOMAINS else domain


def _split_name(full_name: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    parts = (full_name or "").split()
    if not parts:
        return None, None
    return parts[0], " ".join(parts[1:]) or None


def web_scraping_lead(lead: Lead, campaign: CampaignTarget, summary: RunSummary) -> dict[str, Any]:
    """One ``POST /webScrapingLeads`` record for a sourced lead.

    Every sourced lead is a business, so ``lead_type`` is ``company`` and the
    business goes under ``company``; the decision maker, when found, is the
    person on the lead. The Lead Hub keeps the whole body as ``raw_payload``,
    so the sourcing details that have no column go under ``sourcing``.
    """
    first_name, last_name = _split_name(lead.decision_maker_name)
    company_name = lead.business_name or lead.name
    source_url = lead.source_url or (lead.source_urls[0] if lead.source_urls else None)
    return {
        "lead_type": "company",
        "lead_source": _domain(source_url) or "lead-sourcing",
        "first_name": first_name,
        "last_name": last_name,
        "company_name": company_name,
        "email": lead.personal_email or lead.business_email,
        "phone": lead.phone,
        "job_title": lead.decision_maker_role,
        "country": lead.country,
        "status": "new",
        "company": {
            "legal_name": company_name,
            "industry": lead.category,
            "category": lead.category,
            "website": lead.website,
            "domain": _domain(lead.website),
            "phone": lead.phone,
            "email": lead.business_email,
            "address": lead.address,
            "city": lead.city,
            "state": lead.state,
            "country": lead.country,
            "rating": lead.rating,
            "review_count": lead.review_count,
            "google_place_id": lead.google_place_id,
        },
        "sourcing": {
            "campaign_id": campaign.campaign_id,
            "campaign_name": campaign.campaign_name,
            "run_id": summary.run_id,
            "scraped_at": summary.completed_at.isoformat(),
            "verification_status": lead.verification_status,
            "confidence_score": lead.confidence_score,
            "lead_score": lead.lead_score,
            "marketing_notes": lead.marketing_notes,
            "secondary_email": lead.business_email if lead.personal_email else None,
            "linkedin_url": lead.linkedin_url,
            "company_linkedin_url": lead.company_linkedin_url,
            "source_url": source_url,
            "source_urls": lead.source_urls,
            "google_maps_url": lead.google_maps_url,
            "business_status": lead.business_status,
            "found_by": lead.found_by,
        },
    }


def _error_detail(response: requests.Response) -> str:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return f"HTTP {response.status_code}: {detail or response.text[:300] or response.reason}"


def send_to_lead_hub(
    campaign: CampaignTarget,
    leads: Sequence[Lead],
    summary: RunSummary,
) -> tuple[bool, str]:
    """POST the run's leads to the Lead Hub. Raises RuntimeError if it rejects them."""
    settings = get_settings()
    if not settings.LEAD_HUB_API_URL:
        return False, "LEAD_HUB_API_URL is not configured; results remain available for CSV export."
    if not leads:
        return True, "No leads to send to the Lead Hub."

    url = f"{settings.LEAD_HUB_API_URL.rstrip('/')}/webScrapingLeads"
    records = [web_scraping_lead(lead, campaign, summary) for lead in leads]
    saved = 0
    for start in range(0, len(records), MAX_BATCH_SIZE):
        batch = records[start:start + MAX_BATCH_SIZE]
        response = requests.post(url, json=batch, timeout=settings.LEAD_HUB_TIMEOUT_SECONDS)
        if response.status_code != 201:
            raise RuntimeError(
                f"Lead Hub rejected leads {start + 1}-{start + len(batch)} "
                f"({saved} already saved): {_error_detail(response)}"
            )
        saved += len(batch)
    return True, f"Sent {saved} leads to the Lead Hub."
