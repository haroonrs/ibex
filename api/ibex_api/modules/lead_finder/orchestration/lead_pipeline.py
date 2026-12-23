from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
import logging
import threading
from typing import List, Optional
from uuid import uuid4

from ibex_api.modules.lead_finder.lead_quality import score_and_deduplicate_leads
from ibex_api.modules.lead_finder.schemas import (
    CampaignTarget,
    Lead,
    LeadSource,
    RunSummary,
    DiscoveryMetrics,
    DiscoveryOptions,
)
from ibex_api.modules.lead_finder.orchestration.discovery_v2 import ProgressCallback, discover_sources_v2
from ibex_api.modules.lead_finder.orchestration.enrichment import StopCheck, enrich_sources
from ibex_api.modules.lead_finder.usage import RunUsage, submit_in_context, track_usage

logger = logging.getLogger(__name__)


def run_sourcing_campaign_v2(
    campaign_target: CampaignTarget,
    source_count: int,
    lead_count: int,
    discovery_options: DiscoveryOptions,
    progress: Optional[ProgressCallback] = None,
    usage: Optional[RunUsage] = None,
    should_stop: Optional[StopCheck] = None,
) -> tuple[List[LeadSource], List[Lead], RunSummary, DiscoveryMetrics]:
    """V2: deterministic multi-provider discovery, then evidence-first
    enrichment (orchestration/enrichment.py).

    Enrichment batches run ``enrichment_concurrency`` at a time; no new batch
    starts once enough leads are found. ``progress`` receives stage events
    (the "enriching" ones carry the best leads so far under ``leads``).
    Once ``should_stop()`` is true (the person pressed Stop), the run ends
    within about a second with the leads qualified so far.
    """
    started_at = datetime.now(timezone.utc)
    run_id = str(uuid4())
    usage = usage or RunUsage()
    if discovery_options.google_max_requests:
        usage.limits["google_places_requests"] = discovery_options.google_max_requests
    stopped = should_stop or (lambda: False)
    with track_usage(usage):
        sources, discovery_metrics = discover_sources_v2(
            campaign_target,
            source_count,
            lead_count,
            discovery_options,
            progress=progress,
            should_stop=stopped,
        )
        batches = [
            sources[offset : offset + discovery_options.enrichment_batch_size]
            for offset in range(0, len(sources), discovery_options.enrichment_batch_size)
        ]
        accumulated_leads: List[Lead] = []
        leads: List[Lead] = []
        failures: List[Exception] = []
        researched = 0
        researched_lock = threading.Lock()

        def report() -> None:
            if progress:
                progress({
                    "stage": "enriching",
                    "batches_done": discovery_metrics.enrichment_batches,
                    "batches_total": len(batches),
                    "sources_total": len(sources),
                    "sources_researched": researched,
                    "sources_attempted": discovery_metrics.sources_attempted,
                    "leads_found": len(leads),
                    "lead_target": lead_count,
                    "leads": leads,
                })

        def source_done() -> None:
            nonlocal researched
            with researched_lock:
                researched += 1
            report()

        report()
        pending: dict[Future, list[LeadSource]] = {}
        next_batch = 0
        pool = ThreadPoolExecutor(max_workers=discovery_options.enrichment_concurrency)
        try:
            while not stopped():
                while (
                    next_batch < len(batches)
                    and len(pending) < discovery_options.enrichment_concurrency
                    and len(leads) < lead_count
                ):
                    batch = batches[next_batch]
                    next_batch += 1
                    # In-flight batches will also return leads, so this asks
                    # each one for at most what is still missing.
                    want = min(lead_count - len(leads), len(batch))
                    pending[submit_in_context(
                        pool, enrich_sources, batch, want, campaign_target,
                        discovery_options.find_decision_makers, source_done,
                        discovery_options.search_for_emails, stopped,
                    )] = batch
                if not pending:
                    break
                # A timeout, so a stop request is noticed within a second.
                done, _ = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
                for future in done:
                    batch = pending.pop(future)
                    discovery_metrics.enrichment_batches += 1
                    discovery_metrics.sources_attempted += len(batch)
                    try:
                        accumulated_leads.extend(future.result())
                    except Exception as exc:  # one failed batch shouldn't sink the whole run
                        logger.exception("V2 enrichment batch failed")
                        discovery_metrics.enrichment_errors += 1
                        failures.append(exc)
                        continue
                    leads = score_and_deduplicate_leads(accumulated_leads)[:lead_count]
                report()
        finally:
            # On a stop, in-flight batches are abandoned (they skip their AI
            # call); the run returns the leads qualified so far.
            pool.shutdown(wait=not stopped(), cancel_futures=True)
        if failures and not accumulated_leads and not stopped():
            raise failures[0]

    discovery_metrics.leads_before_global_deduplication = len(accumulated_leads)
    for lead in leads:
        lead.run_id = run_id
    completed_at = datetime.now(timezone.utc)
    summary = RunSummary(
        run_id=run_id,
        campaign_id=campaign_target.campaign_id,
        campaign_name=campaign_target.campaign_name,
        started_at=started_at,
        completed_at=completed_at,
        duration_seconds=round((completed_at - started_at).total_seconds(), 3),
        sources_discovered=len(sources),
        leads_returned=len(leads),
        verified_leads=sum(lead.verification_status == "verified" for lead in leads),
        enriched_leads=sum(lead.verification_status == "enriched" for lead in leads),
        incomplete_leads=sum(lead.verification_status == "incomplete" for lead in leads),
        discovery_metrics=discovery_metrics.model_dump(),
        usage=usage.snapshot(),
        stopped_early=stopped(),
    )
    return sources, leads, summary, discovery_metrics
