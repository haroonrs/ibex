"""Deterministic, multi-provider candidate discovery for the V2 pipeline."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
import logging
import re
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import requests

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.schemas import CampaignTarget, DiscoveryMetrics, DiscoveryOptions, LeadSource
from ibex_api.modules.lead_finder.tools.google_places import LIMIT_REACHED, Rectangle, grid_cells, search_google_places
from ibex_api.modules.lead_finder.tools.foursquare_places import search_foursquare
from ibex_api.modules.lead_finder.tools.openstreetmap import place_bounds, search_openstreetmap
from ibex_api.modules.lead_finder.tools.overture_places import search_overture
from ibex_api.modules.lead_finder.tools.search_chain import search as web_search_results
from ibex_api.modules.lead_finder.tools.yellow_pages import PAGE_SIZE as YELLOW_PAGES_PAGE_SIZE, search_yellow_pages
from ibex_api.modules.lead_finder.usage import count_call, submit_in_context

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
    # Google Places only: the map cell (south, west, north, east) this query searches.
    cell: Optional[Rectangle] = None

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
    # Set by a fetcher that already knows this result must not be used (for
    # example a business in another city); counted under that name.
    reject_reason: Optional[str] = None
    # Every source that listed this business; a merge adds the other source.
    found_by: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.found_by:
            self.found_by = [self.provider]


PageCursor = str | int | None
ProviderFetcher = Callable[
    [DiscoveryQuery, PageCursor, int],
    tuple[list[Candidate], PageCursor, Optional[str]],
]
# Receives progress events such as {"stage": "discovering", "queries_executed": 3, ...}.
ProgressCallback = Callable[[dict[str, Any]], None]


# Directory sites: a business's page there is not its own website.
DIRECTORY_HOSTS = (
    "yellowpages.com", "sulekha.com", "openstreetmap.org", "overturemaps.org", "foursquare.com", "google.com",
    # Pages Yellow Pages hosts for listed businesses.
    "localsearch.com", "placeweb.site", "yp.com",
)
DIRECTORY_PROVIDERS = {
    "yellow_pages", "openstreetmap", "overture", "foursquare", "sulekha", "chambers", "google_places",
}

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


def _overture_fetch(
    query: DiscoveryQuery,
    cursor: PageCursor,
    page_size: int,
) -> tuple[list[Candidate], PageCursor, Optional[str]]:
    """Businesses from Overture Maps places (open data, free, worldwide), one
    page: the city's businesses for the industry that have a phone, website or
    email and aren't closed."""
    businesses, error = search_overture(query.category, query.place, query.country)
    if error:
        return [], None, error
    candidates = [
        Candidate(
            provider=query.provider,
            name=item["name"],
            url=item["website"] or item["map_url"],
            category=query.category,
            city=query.location,
            address=item["address"],
            phone=item["phone"],
            email=item["email"],
            business_types=item["types"],
            evidence_urls=[u for u in (item["website"], item["map_url"]) if u],
            structured=True,
        )
        for item in businesses
    ]
    return candidates, None, None


def _foursquare_fetch(
    query: DiscoveryQuery,
    cursor: PageCursor,
    page_size: int,
) -> tuple[list[Candidate], PageCursor, Optional[str]]:
    """Businesses from Foursquare Open Source Places (free, US only), one page:
    the city's places for the industry that have a phone, website or email, aren't
    closed and were refreshed recently. Does nothing without a Foursquare token."""
    businesses, error = search_foursquare(query.category, query.location, query.country, query.region)
    if error:
        return [], None, error
    candidates = [
        Candidate(
            provider=query.provider,
            name=item["name"],
            url=item["website"] or item["map_url"],
            category=query.category,
            city=query.location,
            address=item["address"],
            phone=item["phone"],
            email=item["email"],
            business_types=item["types"],
            evidence_urls=[u for u in (item["website"], item["map_url"]) if u],
            structured=True,
        )
        for item in businesses
    ]
    return candidates, None, None


_STATE_ZIP = re.compile(r"^[A-Z]{2}\s+\d{5}(?:-?\d{4})?$")  # ZIP or ZIP+4, with or without the dash


def _norm_place(value: str) -> str:
    text = re.sub(r"[^a-z0-9 ]", " ", value.casefold())
    text = re.sub(r"\bsaint\b", "st", text)
    text = re.sub(r"\bmount\b", "mt", text)
    return " ".join(text.split())


def address_city(address: Optional[str]) -> Optional[str]:
    """The city of a Google-style US address ("5700 Virginia Pkwy, McKinney, TX
    75071, USA"), or ``None`` when the address isn't in that shape."""
    parts = [part.strip() for part in (address or "").split(",") if part.strip()]
    if len(parts) >= 3 and parts[-1].upper() in {"USA", "UNITED STATES"} and _STATE_ZIP.match(parts[-2]):
        return parts[-3]
    return None


def outside_area(address: Optional[str], location: str) -> bool:
    """True only when the address clearly names a different city (or ZIP code)
    than the one searched. An address that can't be read is kept."""
    wanted = location.split(",")[0].strip()
    if not wanted:
        return False
    if wanted.isdigit():  # a ZIP code
        return bool(re.search(r"\b\d{5}\b", address or "")) and wanted[:5] not in (address or "")
    found = address_city(address)
    return found is not None and _norm_place(found) != _norm_place(wanted)


def _google_places_fetch(
    query: DiscoveryQuery,
    cursor: PageCursor,
    page_size: int,
) -> tuple[list[Candidate], PageCursor, Optional[str]]:
    """Businesses from Google Places (paid; only when a run asks for it): one
    page of a text search over this query's map cell. ``cursor`` is Google's
    page token."""
    place = ", ".join(part for part in (query.place, query.country) if part)
    businesses, next_token, error = search_google_places(
        f"{query.category} in {place}", rectangle=query.cell, page_token=str(cursor) if cursor else None
    )
    if error:
        return [], None, error
    # Map cells reach a little past a city's edge. A statewide query (no region
    # on it) has no city to hold results to.
    check_area = bool(query.region) or query.location.strip().isdigit()
    candidates = [
        Candidate(
            provider=query.provider,
            name=item["name"],
            url=item["website"] or item["maps_url"] or "",
            category=query.category,
            city=query.location,
            address=item["address"],
            phone=item["phone"],
            place_id=item["place_id"],
            maps_url=item["maps_url"],
            rating=item["rating"],
            review_count=item["review_count"],
            business_status=item["business_status"],
            business_types=item["types"],
            evidence_urls=[u for u in (item["website"], item["maps_url"]) if u],
            structured=True,
            reject_reason="outside_area" if check_area and outside_area(item["address"], query.location) else None,
        )
        for item in businesses
    ]
    return candidates, next_token, None


def _google_cells_for(query: DiscoveryQuery) -> list[Rectangle]:
    """The map cells covering this query's place, or ``[]`` when the place can't be located."""
    settings = get_settings()
    place = ", ".join(part for part in (query.place, query.country) if part)
    try:
        bounds = place_bounds(place)
    except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
        logger.warning("[Google Places] could not look up the area %r: %s", place, exc)
        return []
    if bounds is None:
        return []
    return grid_cells(bounds, settings.GOOGLE_PLACES_CELL_KM, settings.GOOGLE_PLACES_MAX_CELLS_PER_LOCATION)


def expand_google_cells(
    plan: list[DiscoveryQuery],
    cells_for: Optional[Callable[[DiscoveryQuery], list[Rectangle]]] = None,
) -> list[DiscoveryQuery]:
    """Replace each Google Places query by one query per map cell of its place,
    so a whole city is covered instead of Google's first 60 results. A place
    that can't be located keeps its single, uncelled query."""
    cells_for = cells_for or _google_cells_for
    expanded: list[DiscoveryQuery] = []
    for query in plan:
        cells = cells_for(query) if query.provider == "google_places" and query.cell is None else []
        if cells:
            expanded.extend(replace(query, cell=cell) for cell in cells)
        else:
            expanded.append(query)
    return expanded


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


def _phone_key(phone: Optional[str]) -> Optional[str]:
    """A North American phone number as ``phone:<10 digits>``, or ``None``."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return f"phone:{digits}" if len(digits) == 10 and digits[0] in "23456789" else None


def _candidate_keys(candidate: Candidate) -> list[str]:
    """Every identity a listing can be recognised by: its Google place ID, its
    phone number, and (without a place ID) its website or name. Two listings that
    share any one of them are the same business, even from different sources.
    A website alone never joins two Google places, so chain branches stay apart."""
    keys = []
    if candidate.place_id:
        keys.append(f"place:{candidate.place_id}")
    phone = _phone_key(candidate.phone)
    if phone:
        keys.append(phone)
    primary = _candidate_key(candidate)
    if not primary.startswith("place:"):
        keys.append(primary)
    return list(dict.fromkeys(keys))


def _merge_candidate(existing: Candidate, other: Candidate) -> None:
    """Fill in what ``existing`` lacks from ``other``, a second listing of the
    same business (for example Yellow Pages and Google Places)."""
    for field in ("address", "phone", "place_id", "maps_url", "rating", "review_count", "business_status", "email"):
        if getattr(existing, field) in (None, "") and getattr(other, field) not in (None, ""):
            setattr(existing, field, getattr(other, field))
    if not _is_own_site(existing.url) and _is_own_site(other.url):
        existing.url = other.url  # the business's own site beats a directory page
    existing.business_types = list(dict.fromkeys([*(existing.business_types or []), *(other.business_types or [])])) or None
    existing.evidence_urls = list(dict.fromkeys([*(existing.evidence_urls or []), *(other.evidence_urls or [])])) or None
    existing.structured = existing.structured or other.structured
    existing.found_by = list(dict.fromkeys([*existing.found_by, *other.found_by]))


# Sources that cost money per request. When one is asked for, it is guaranteed
# part of the businesses checked instead of being crowded out by free sources
# that happen to be listed first.
PAID_PROVIDERS = {"google_places"}


def select_candidates(candidates: list[Candidate], limit: int) -> list[Candidate]:
    """The ``limit`` businesses to check. Normally the first ones found (free
    sources first); but a paid source's businesses (including ones another
    source also listed) get up to half the slots, so asking for it always shows."""
    if len(candidates) <= limit:
        return candidates
    paid = [c for c in candidates if PAID_PROVIDERS & set(c.found_by)]
    chosen = {id(c) for c in paid[: (limit + 1) // 2]}
    for candidate in candidates:
        if len(chosen) >= limit:
            break
        chosen.add(id(candidate))
    return [c for c in candidates if id(c) in chosen]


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
        found_by=list(candidate.found_by),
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
    google_unavailable = False
    if provider_fetchers is None and any(query.provider == "google_places" for query in plan):
        if get_settings().GOOGLE_PLACES_API_KEY:
            plan = expand_google_cells(plan)
        else:
            google_unavailable = True
            plan = [query for query in plan if query.provider != "google_places"]
    target = min(1000, max(source_count, lead_count) * options.oversampling_factor)
    metrics = DiscoveryMetrics(
        requested_sources=source_count,
        requested_leads=lead_count,
        raw_candidate_target=target,
        queries_planned=len(plan),
    )
    fetchers = provider_fetchers or {
        "yellow_pages": _yellow_pages_fetch,
        "overture": _overture_fetch,
        "foursquare": _foursquare_fetch,
        "openstreetmap": _openstreetmap_fetch,
        "google_places": _google_places_fetch,
        "web_search": _web_search_fetch,
        "chambers": _web_search_fetch,
        "sulekha": _web_search_fetch,
    }
    accepted: dict[str, Candidate] = {}
    index: dict[str, str] = {}  # any identity of an accepted business -> its key in ``accepted``
    provider_counts: Counter[str] = Counter()
    rejected: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    limit_stops: Counter[str] = Counter()
    error_samples: dict[str, str] = {}
    lock = threading.Lock()
    if google_unavailable:
        errors["google_places"] += 1
        logger.warning("[Google Places] requested but GOOGLE_PLACES_API_KEY is not set; skipping it")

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
            if candidate.reject_reason:
                rejected[candidate.reject_reason] += 1
                continue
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
            keys = _candidate_keys(candidate)
            canonical = next((index[key] for key in keys if key in index), None)
            if canonical is not None:
                existing = accepted[canonical]
                rejected["duplicate" if existing.provider == candidate.provider else "duplicate_across_sources"] += 1
                _merge_candidate(existing, candidate)
                for key in keys:
                    index.setdefault(key, canonical)
                continue
            accepted[keys[0]] = candidate
            for key in keys:
                index[key] = keys[0]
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
            if error and error.startswith(LIMIT_REACHED):
                # A paid source used up its request allowance: nothing was
                # sent, so it is neither an executed query nor an error.
                with lock:
                    limit_stops[query.provider] += 1
                break
            with lock:
                metrics.queries_executed += 1
                if error:
                    errors[query.provider] += 1
                    error_samples.setdefault(query.provider, error[:200])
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

    sources = [_to_source(candidate, campaign.campaign_id) for candidate in select_candidates(list(accepted.values()), source_count)]
    metrics.unique_candidates = len(accepted)
    metrics.sources_selected = len(sources)
    metrics.provider_counts = dict(provider_counts)
    metrics.rejection_counts = dict(rejected)
    metrics.provider_errors = dict(errors)
    metrics.provider_error_samples = dict(error_samples)
    metrics.stopped_by_limit = dict(limit_stops)
    metrics.exhausted_before_target = len(accepted) < target
    return sources, metrics
