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
from tools.google_places import google_places_error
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


PageCursor = str | int | None
ProviderFetcher = Callable[
    [DiscoveryQuery, PageCursor, int],
    tuple[list[Candidate], PageCursor, Optional[str]],
]
# Receives progress events such as {"stage": "discovering", "queries_executed": 3, ...}.
ProgressCallback = Callable[[dict[str, Any]], None]


DIRECTORY_DOMAINS = {
    "yellow_pages": "yellowpages.com",
    "sulekha": "sulekha.com",
}
# A Yellow Pages result is one business only on its listing page (/mip/);
# others are category pages ("Best 30 Dentists in Irvine").
YELLOW_PAGES_LISTING = "/mip/"
# Google Maps through SerpAPI returns up to 20 businesses per page.
MAPS_PAGE_SIZE = 20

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
        )
        for location in locations
        for category in categories
        for provider in dict.fromkeys(options.providers)
    ]
    return queries[: options.max_queries]


def _google_places_fetch(
    query: DiscoveryQuery,
    cursor: PageCursor,
    page_size: int,
) -> tuple[list[Candidate], PageCursor, Optional[str]]:
    api_key = get_settings().GOOGLE_PLACES_API_KEY
    if not api_key:
        return [], None, "GOOGLE_PLACES_API_KEY is not configured"

    params = {"query": f"{query.category} in {query.place}", "key": api_key}
    if isinstance(cursor, str):
        # Google documents a short activation delay for next_page_token.
        time.sleep(2)
        params = {"pagetoken": cursor, "key": api_key}
    try:
        response = requests.get(
            "https://maps.googleapis.com/maps/api/place/textsearch/json",
            params=params,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        return [], None, str(exc)
    if payload.get("status") not in ("OK", "ZERO_RESULTS"):
        status = payload.get("status", "Places error")
        return [], None, google_places_error(status, payload.get("error_message"))
    # Counted only once Google accepted the request (denied calls aren't billed).
    count_call("places_text_searches")

    items = payload.get("results", [])[:page_size]
    place_ids = [item.get("place_id") for item in items if item.get("place_id")]
    # Detail lookups are independent, so they run in parallel (one at a time
    # made Places the slowest provider).
    count_call("places_details", len(place_ids))
    workers = max(1, min(get_settings().PLACES_DETAILS_CONCURRENCY, len(place_ids) or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        details_by_id = dict(zip(place_ids, pool.map(lambda pid: _place_details(pid, api_key), place_ids)))

    candidates: list[Candidate] = []
    for item in items:
        place_id = item.get("place_id")
        details = details_by_id.get(place_id, {}) if place_id else {}
        url = details.get("website") or details.get("url")
        candidates.append(
            Candidate(
                provider=query.provider,
                name=item.get("name") or details.get("name") or "",
                url=url or "",
                category=query.category,
                city=query.location,
                address=item.get("formatted_address"),
                phone=details.get("formatted_phone_number"),
                place_id=place_id,
                maps_url=details.get("url"),
                rating=item.get("rating"),
                review_count=item.get("user_ratings_total"),
                business_status=item.get("business_status") or details.get("business_status"),
                business_types=item.get("types") or details.get("types") or [],
                evidence_urls=[value for value in (details.get("url"), url) if value],
            )
        )
    return candidates, payload.get("next_page_token"), None


def _place_details(place_id: str, api_key: str) -> dict[str, Any]:
    try:
        response = requests.get(
            "https://maps.googleapis.com/maps/api/place/details/json",
            params={
                "place_id": place_id,
                "fields": "name,website,formatted_phone_number,url,business_status,types",
                "key": api_key,
            },
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        logger.warning("V2 Places detail lookup failed for %s", place_id)
        return {}
    return payload.get("result", {}) if payload.get("status") == "OK" else {}


def _serp_maps_fetch(
    query: DiscoveryQuery,
    cursor: PageCursor,
    page_size: int,
) -> tuple[list[Candidate], PageCursor, Optional[str]]:
    """Google Maps results through SerpAPI: individual businesses with phone,
    website and Google place ID, up to 20 per search. (A plain Google search
    for "restaurants Irvine" returns list pages such as "THE 10 BEST
    Restaurants in Irvine" instead of restaurants.)"""
    api_key = get_settings().SERP_API_KEY
    if not api_key:
        return [], None, "SERP_API_KEY is not configured"
    start = int(cursor or 0)
    count_call("serpapi_searches")
    try:
        response = requests.get(
            "https://serpapi.com/search.json",
            params={
                "engine": "google_maps",
                "type": "search",
                "q": f"{query.category} in {query.place}",
                "start": start,
                "api_key": api_key,
            },
            timeout=get_settings().SERPAPI_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        return [], None, str(exc)
    if payload.get("error"):
        # SerpAPI reports an empty result page as an error.
        if "hasn't returned any results" in str(payload["error"]):
            return [], None, None
        return [], None, str(payload["error"])

    results = payload.get("local_results") or []
    candidates = []
    # The whole page is kept: the search costs the same however many are used.
    for item in results:
        website = item.get("website") or ""
        maps_url = f"https://www.google.com/maps/place/?q=place_id:{item['place_id']}" if item.get("place_id") else None
        candidates.append(
            Candidate(
                provider=query.provider,
                name=item.get("title") or "",
                # Maps-only businesses are still worth a website lookup in enrichment.
                url=website or maps_url or "",
                category=query.category,
                city=query.location,
                address=item.get("address"),
                phone=item.get("phone"),
                place_id=item.get("place_id"),
                maps_url=maps_url,
                rating=item.get("rating"),
                review_count=item.get("reviews"),
                business_status="CLOSED_PERMANENTLY" if "permanently closed" in str(item.get("open_state", "")).lower() else None,
                business_types=item.get("types") or ([item["type"]] if item.get("type") else []),
                evidence_urls=[value for value in (maps_url, website) if value],
            )
        )
    has_more = bool((payload.get("serpapi_pagination") or {}).get("next")) and len(results) >= MAPS_PAGE_SIZE
    return candidates, (start + MAPS_PAGE_SIZE if has_more else None), None


def _serp_fetch(
    query: DiscoveryQuery,
    cursor: PageCursor,
    page_size: int,
) -> tuple[list[Candidate], PageCursor, Optional[str]]:
    api_key = get_settings().SERP_API_KEY
    if not api_key:
        return [], None, "SERP_API_KEY is not configured"
    page = int(cursor or 0)

    region = f" {query.region}" if query.region else ""
    if query.provider in DIRECTORY_DOMAINS:
        search_query = f'site:{DIRECTORY_DOMAINS[query.provider]} "{query.category}" "{query.location}"{region}'
    elif query.provider == "chambers":
        search_query = f'"{query.category}" "{query.location}"{region} chamber of commerce directory'
    else:
        search_query = f'"{query.category}" "{query.location}"{region} business contact'
    count_call("serpapi_searches")
    try:
        response = requests.get(
            "https://serpapi.com/search.json",
            params={
                "q": search_query,
                "api_key": api_key,
                "engine": "google",
                "num": page_size,
                "start": page * page_size,
            },
            timeout=get_settings().SERPAPI_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        return [], None, str(exc)
    if payload.get("error"):
        return [], None, str(payload["error"])

    results = payload.get("organic_results", [])[:page_size]
    candidates = [
        Candidate(
            provider=query.provider,
            name=item.get("title") or "",
            url=item.get("link") or "",
            category=query.category,
            city=query.location,
            evidence_urls=[item["link"]] if item.get("link") else [],
        )
        for item in results
    ]
    next_page = page + 1 if len(results) == page_size else None
    return candidates, next_page, None


def _candidate_key(candidate: Candidate) -> str:
    if candidate.place_id:
        return f"place:{candidate.place_id}"
    host = urlparse(candidate.url).netloc.lower().removeprefix("www.")
    is_directory = candidate.provider in {*DIRECTORY_DOMAINS, "chambers"}
    if host and not is_directory and host != "google.com" and not host.endswith("google.com"):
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
            if candidate.provider in {*DIRECTORY_DOMAINS, "chambers"}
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
        "google_places": _google_places_fetch,
        "web_search": _serp_maps_fetch,
        "yellow_pages": _serp_fetch,
        "chambers": _serp_fetch,
        "sulekha": _serp_fetch,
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
            if candidate.provider == "yellow_pages" and YELLOW_PAGES_LISTING not in candidate.url:
                rejected["directory_category_page"] += 1
                continue
            # Map results are single businesses; web results may be lists or articles.
            if not candidate.place_id and is_listing_or_article(candidate):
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

    # The plan is ordered by source priority (Google Places first). Queries run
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
