"""Deterministic, multi-provider candidate discovery for the V2 pipeline."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
import logging
import re
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import requests

from config.settings import get_settings
from schemas import CampaignTarget, DiscoveryMetrics, DiscoveryOptions, LeadSource
from tools.openstreetmap import search_openstreetmap
from tools.search_chain import search as web_search_results
from tools.yellow_pages import PAGE_SIZE as YELLOW_PAGES_PAGE_SIZE, search_yellow_pages
from usage import count_call, submit_in_context

logger = logging.getLogger(__name__)
REQUEST_TIMEOUT = 10


@dataclass(frozen=True)
class DiscoveryQuery:
    provider: str
    category: str
    location: str
    # State/region added to the search text so "Irvine" means Irvine, California.
    region: str = ""
    country: str = ""

    @property
    def place(self) -> str:
        return f"{self.location}, {self.region}" if self.region else self.location


@dataclass
class Candidate:
    provider: str
    name: str
    url: str
    category: str
    city: str
    address: Optional[str] = None
    phone: Optional[str] = None
    place_id: Optional[str] = None
    maps_url: Optional[str] = None
    rating: Optional[float] = None
    review_count: Optional[int] = None
    business_status: Optional[str] = None
    business_types: list[str] | None = None
    evidence_urls: list[str] | None = None
    email: Optional[str] = None
    # A directory/map entry for one business (not a web page that might be a
    # list or an article).
    structured: bool = False


PageCursor = str | int | None
ProviderFetcher = Callable[
    [DiscoveryQuery, PageCursor, int],
    tuple[list[Candidate], PageCursor, Optional[str]],
]
# Receives progress events such as {"stage": "discovering", "queries_executed": 3, ...}.
ProgressCallback = Callable[[dict[str, Any]], None]


# Directory sites: a business's page there is not its own website.
DIRECTORY_HOSTS = (
    "yellowpages.com", "sulekha.com", "openstreetmap.org", "google.com",
    # Pages Yellow Pages hosts for listed businesses.
    "localsearch.com", "placeweb.site", "yp.com",
)
DIRECTORY_PROVIDERS = {"yellow_pages", "openstreetmap", "sulekha", "chambers"}

# Sites whose pages describe many businesses (reviews, delivery, listicles,
# news): a result there is never one business's own page.
AGGREGATOR_DOMAINS = (
    "yelp.com", "tripadvisor.com", "opentable.com", "doordash.com", "ubereats.com", "grubhub.com",
    "postmates.com", "seamless.com", "zomato.com", "menupages.com", "allmenus.com", "restaurantji.com",
    "restaurantguru.com", "foursquare.com", "eater.com", "timeout.com", "thrillist.com", "theinfatuation.com",
    "wanderlog.com", "mapquest.com", "bbb.org", "nextdoor.com", "angi.com", "thumbtack.com", "houzz.com",
    "expertise.com", "healthgrades.com", "zocdoc.com", "vitals.com", "avvo.com", "justia.com", "findlaw.com",
    "superpages.com", "manta.com", "chamberofcommerce.com", "cylex.us.com", "hotfrog.com", "birdeye.com",
    "whatsyourhours.com", "n2local.com", "facebook.com", "instagram.com", "linkedin.com", "reddit.com",
    "wikipedia.org", "youtube.com", "tiktok.com", "medium.com", "patch.com", "shoutoutdfw.com",
    "voyagela.com", "canvasrebel.com", "glossy.co",
)
# Titles of list pages and articles rather than a business: "THE 10 BEST
# Restaurants in Irvine", "Top 20 Salons near me", "Meet Jennifer Cahill".
LISTICLE_TITLE = re.compile(
    r"\b(?:top|best)\s+\d+\b|\b\d+\s+(?:best|top|great|must|popular)\b|^(?:the\s+)?best\b|\bnear me\b"
    r"|\blist of\b|\bdirectory\b|\bguide to\b|\bwhere to\b|\bplaces to\b|^meet\b|\binterview\b",
    re.IGNORECASE,
)


def _host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def _is_own_site(url: str) -> bool:
    host = _host(url)
    return bool(host) and not any(host == d or host.endswith(f".{d}") for d in DIRECTORY_HOSTS)


def is_listing_or_article(candidate: "Candidate") -> bool:
    """A search result about many businesses (a list, directory category or
    article) rather than one business."""
    host = _host(candidate.url)
    if any(host == d or host.endswith(f".{d}") for d in AGGREGATOR_DOMAINS):
        return True
    title = candidate.name.strip()
    if LISTICLE_TITLE.search(title):
        return True
    # "Restaurants in Irvine, CA" / "Hospitality near Irvine, CA"
    category = candidate.category.strip().lower()
    return bool(category) and re.match(rf"{re.escape(category)}\s+(?:in|near|around)\b", title.lower()) is not None


def build_discovery_plan(
    campaign: CampaignTarget,
    options: DiscoveryOptions,
) -> list[DiscoveryQuery]:
    categories = list(dict.fromkeys(campaign.industries + campaign.subcategories))
    locations = campaign.cities_or_areas or [campaign.state or campaign.country]
    region = (campaign.state or "").strip()
    queries = [
        DiscoveryQuery(
            provider=provider,
            category=category,
            location=location,
            region=region if region and region.lower() not in location.lower() else "",
            country=campaign.country,
        )
        for location in locations
        for category in categories
        for provider in dict.fromkeys(options.providers)
    ]
    return queries[: options.max_queries]


US_COUNTRIES = {"united states", "usa", "us", "united states of america"}


def _yellow_pages_fetch(
    query: DiscoveryQuery,
    cursor: PageCursor,
    page_size: int,
) -> tuple[list[Candidate], PageCursor, Optional[str]]:
    """Businesses from Yellow Pages search pages (US only, free): 30 per page,
    almost all with a phone number."""
    if query.country and query.country.strip().lower() not in US_COUNTRIES:
        return [], None, None
    page = int(cursor or 1)
    businesses, error = search_yellow_pages(query.category, query.place, page)
    if error:
        return [], None, error
    candidates = [
        Candidate(
            provider=query.provider,
            name=item["name"],
            url=item["website"] or item["listing_url"] or "",
            category=query.category,
            city=query.location,
            address=item["address"],
            phone=item["phone"],
            business_types=item["categories"],
            evidence_urls=[u for u in (item["listing_url"], item["website"]) if u],
            structured=True,
        )
        for item in businesses
    ]
    has_more = len(businesses) >= YELLOW_PAGES_PAGE_SIZE
    return candidates, (page + 1 if has_more else None), None


def _openstreetmap_fetch(
    query: DiscoveryQuery,
    cursor: PageCursor,
    page_size: int,
) -> tuple[list[Candidate], PageCursor, Optional[str]]:
    """Businesses mapped in OpenStreetMap (worldwide, free), one page."""
    place = ", ".join(part for part in (query.place, query.country) if part)
    businesses, error = search_openstreetmap(query.category, place)
    if error:
        return [], None, error
    candidates = [
        Candidate(
            provider=query.provider,
            name=item["name"],
            url=item["website"] or item["osm_url"],
            category=query.category,
            city=query.location,
            address=item["address"],
            phone=item["phone"],
            email=item["email"],
            business_types=item["types"],
            evidence_urls=[u for u in (item["osm_url"], item["website"]) if u],
            structured=True,
        )
        for item in businesses
    ]
    return candidates, None, None


def _web_search_fetch(
    query: DiscoveryQuery,
    cursor: PageCursor,
    page_size: int,
) -> tuple[list[Candidate], PageCursor, Optional[str]]:
    """Organic results from the free search chain (SearXNG, DDGS, ...). List
    pages and articles among them are rejected later."""
    page = int(cursor or 1)
    region = f" {query.region}" if query.region else ""
    if query.provider == "sulekha":
        search_query = f'site:sulekha.com "{query.category}" "{query.location}"{region}'
    elif query.provider == "chambers":
        search_query = f'"{query.category}" "{query.location}"{region} chamber of commerce directory'
    else:
        search_query = f'"{query.category}" "{query.location}"{region} business contact'
    results, error = web_search_results(search_query, page_size, page)
    if error:
        return [], None, error
    candidates = [
        Candidate(
            provider=query.provider,
            name=item["title"],
            url=item["link"],
            category=query.category,
            city=query.location,
            evidence_urls=[item["link"]],
        )
        for item in results
    ]
    next_page = page + 1 if len(results) >= page_size else None
    return candidates, next_page, None


def _candidate_key(candidate: Candidate) -> str:
    if candidate.place_id:
        return f"place:{candidate.place_id}"
    host = _host(candidate.url)
    on_directory = any(host == d or host.endswith(f".{d}") for d in DIRECTORY_HOSTS)
    # Chamber results are pages on the chamber's site, not the business's.
    if host and not on_directory and candidate.provider not in {"chambers", "sulekha"}:
        return f"domain:{host}"
    normalized = "".join(ch for ch in candidate.name.lower() if ch.isalnum())
    location = "".join(ch for ch in candidate.city.lower() if ch.isalnum())
    return f"name:{normalized}:{location}"


def _to_source(candidate: Candidate, campaign_id: str) -> LeadSource:
    provider_label = candidate.provider.replace("_", " ")
    return LeadSource(
        campaign_id=campaign_id,
        source_name=candidate.name,
        url=candidate.url,
        why_relevant=f"Found by {provider_label} for {candidate.category} in {candidate.city}.",
        source_type=candidate.provider,
        category=candidate.category,
        business_address=candidate.address,
        city=candidate.city,
        public_phone=candidate.phone,
        public_email=candidate.email,
        google_place_id=candidate.place_id,
        google_maps_url=candidate.maps_url,
        rating=candidate.rating,
        review_count=candidate.review_count,
        business_status=candidate.business_status,
        business_types=candidate.business_types or [],
        evidence_urls=candidate.evidence_urls or [candidate.url],
        verification_status="discovered",
        stitching_instructions=(
            "Use this public directory result to locate and verify the official business website."
            if candidate.provider in DIRECTORY_PROVIDERS and not _is_own_site(candidate.url)
            else "Inspect the official Contact or About page for contact details."
        ),
    )


def discover_sources_v2(
    campaign: CampaignTarget,
    source_count: int,
    lead_count: int,
    options: DiscoveryOptions,
    provider_fetchers: Optional[dict[str, ProviderFetcher]] = None,
    progress: Optional[ProgressCallback] = None,
    should_stop: Optional[Callable[[], bool]] = None,
) -> tuple[list[LeadSource], DiscoveryMetrics]:
    stopped = should_stop or (lambda: False)
    plan = build_discovery_plan(campaign, options)
    target = min(1000, max(source_count, lead_count) * options.oversampling_factor)
    metrics = DiscoveryMetrics(
        requested_sources=source_count,
        requested_leads=lead_count,
        raw_candidate_target=target,
        queries_planned=len(plan),
    )
    fetchers = provider_fetchers or {
        "yellow_pages": _yellow_pages_fetch,
        "openstreetmap": _openstreetmap_fetch,
        "web_search": _web_search_fetch,
        "chambers": _web_search_fetch,
        "sulekha": _web_search_fetch,
    }
    accepted: dict[str, Candidate] = {}
    provider_counts: Counter[str] = Counter()
    rejected: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    lock = threading.Lock()

    def report() -> None:
        if progress:
            progress({
                "stage": "discovering",
                "queries_executed": metrics.queries_executed,
                "queries_planned": metrics.queries_planned,
                "unique_candidates": len(accepted),
                "candidate_target": target,
            })

    def accept(candidates: list[Candidate]) -> None:
        """Merge one page of results (caller holds the lock)."""
        metrics.raw_candidates += len(candidates)
        for candidate in candidates:
            if not candidate.name.strip():
                rejected["missing_name"] += 1
                continue
            if not candidate.url.strip():
                rejected["missing_url"] += 1
                continue
            if (candidate.business_status or "").upper() in {"CLOSED_PERMANENTLY", "CLOSED"}:
                rejected["closed_business"] += 1
                continue
            # Map and directory entries are single businesses; web results
            # may be lists or articles.
            if not (candidate.place_id or candidate.structured) and is_listing_or_article(candidate):
                rejected["list_or_article"] += 1
                continue
            key = _candidate_key(candidate)
            if key in accepted:
                rejected["duplicate"] += 1
                continue
            accepted[key] = candidate
            provider_counts[candidate.provider] += 1

    def run_query(query: DiscoveryQuery, accepted_before: int) -> list[list[Candidate]]:
        """Fetch one query's result pages; merging happens later, in plan order."""
        fetcher = fetchers.get(query.provider)
        if not fetcher:
            with lock:
                rejected["unsupported_provider"] += 1
            return []
        pages: list[list[Candidate]] = []
        cursor: PageCursor = None
        for _ in range(options.max_pages_per_query):
            if stopped():
                break
            candidates, next_cursor, error = fetcher(query, cursor, options.results_per_query)
            with lock:
                metrics.queries_executed += 1
                if error:
                    errors[query.provider] += 1
                report()
            if error:
                logger.warning(
                    "V2 provider request failed provider=%s category=%r location=%r error=%s",
                    query.provider,
                    query.category,
                    query.place,
                    error,
                )
                break
            pages.append(candidates)
            fetched = sum(len(page) for page in pages)
            if next_cursor is None or accepted_before + fetched >= target:
                break
            cursor = next_cursor
        return pages

    # The plan is ordered by source priority (providers in the order given). Queries run
    # in parallel chunks, and each chunk's results are merged in plan order, so
    # higher-priority sources still fill the target first; no further chunk
    # starts once the target is reached.
    report()
    workers = max(1, min(get_settings().DISCOVERY_CONCURRENCY, len(plan) or 1))
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        for start in range(0, len(plan), workers):
            if len(accepted) >= target or stopped():
                break
            chunk = plan[start : start + workers]
            futures = [submit_in_context(pool, run_query, query, len(accepted)) for query in chunk]
            # Checked every second, so a stop doesn't wait for a slow search.
            while not stopped() and not all(future.done() for future in futures):
                wait(futures, timeout=1)
            if stopped():
                break
            for future in futures:
                for page in future.result():
                    with lock:
                        accept(page)
            with lock:
                report()
    finally:
        pool.shutdown(wait=not stopped(), cancel_futures=True)

    sources = [_to_source(candidate, campaign.campaign_id) for candidate in accepted.values()]
    sources = sources[:source_count]
    metrics.unique_candidates = len(accepted)
    metrics.sources_selected = len(sources)
    metrics.provider_counts = dict(provider_counts)
    metrics.rejection_counts = dict(rejected)
    metrics.provider_errors = dict(errors)
    metrics.exhausted_before_target = len(accepted) < target
    return sources, metrics
