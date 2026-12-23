"""Free business discovery from Overture Maps places (a public, open dataset on
S3, no key, no account). A city's bounding box is found with Nominatim, then
DuckDB reads only that area of the places files and keeps the businesses for
the industry, with whatever phone, website and email the dataset has.

Quality is uneven, so results are filtered: closed businesses, low-confidence
records, records with no way to contact them, link shorteners and social pages
given as a website, and (for US searches) emails on a foreign country domain
are all dropped. ``OVERTURE_PLACES_PATH`` can point at a local copy.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.tools.openstreetmap import place_bounds
from ibex_api.modules.lead_finder.usage import count_call

logger = logging.getLogger(__name__)

BUCKET = "overturemaps-us-west-2"
# Used when the newest release can't be looked up.
FALLBACK_RELEASE = "2026-10-21.0"
RELEASE_CACHE_SECONDS = 86_400
US_COUNTRIES = {"united states", "usa", "us", "united states of america"}

# Industry keywords -> Overture category names. A record matches when its
# primary category, its basic category or any level of its category hierarchy is
# one of them. The first keyword found in the category wins, so the more
# specific ones come first. Names were checked against the 2026-10-21 release.
CATEGORY_TERMS: list[tuple[tuple[str, ...], list[str]]] = [
    (("orthodont", "dentist", "dental", "oral surg", "endodont"),
     ["dental_clinic", "general_dentistry", "cosmetic_dentistry", "pediatric_dentistry", "oral_and_maxillofacial_surgery"]),
    (("chiropract",), ["chiropractic"]),
    (("veterinar", "animal hospital"), ["veterinarian", "animal_hospital"]),
    (("pharmac", "drugstore"), ["pharmacy"]),
    (("urgent care", "clinic", "medical", "imaging", "dialysis"),
     ["urgent_care_clinic", "primary_care_or_general_clinic", "medical_service"]),
    (("doctor", "physician", "dermatolog", "pediatric"), ["doctors_office", "family_practice", "pediatric_clinic"]),
    (("coffee", "café", "cafe"), ["coffee_shop", "cafe"]),
    (("bubble tea", "juice"), ["bubble_tea_shop", "smoothie_juice_bar"]),
    (("ice cream",), ["ice_cream_shop"]),
    (("bakery", "bakeries", "donut", "dessert", "sweet"), ["bakery", "dessert_shop"]),
    (("food truck", "fast food"), ["fast_food_restaurant"]),
    (("restaurant", "diner", "eatery"), ["restaurant"]),
    (("bar", "pub", "brewer"), ["bar", "pub", "brewery"]),
    (("barber",), ["barber"]),
    (("hair",), ["hair_salon", "barber"]),
    (("nail", "lash", "brow", "threading", "tanning", "med spa", "beauty", "salon", "spa"),
     ["nail_salon", "beauty_salon", "day_spa", "medical_spa"]),
    (("yoga", "pilates", "crossfit", "gym", "fitness"), ["gym", "yoga_studio", "pilates_studio", "fitness_trainer"]),
    (("martial",), ["martial_arts_club"]),
    (("dance",), ["dance_studio"]),
    (("tire",), ["tire_shop"]),
    (("car wash",), ["car_wash"]),
    (("auto", "body shop", "oil change", "mechanic"), ["automotive_repair", "auto_body_shop", "oil_change_station"]),
    (("attorney", "lawyer", "law firm", "legal"), ["attorney_or_law_firm", "legal_service"]),
    (("account", "bookkeep", "cpa", "tax"), ["accountant", "bookkeeper", "tax_service"]),
    (("insurance",), ["insurance_agency"]),
    (("real estate", "realtor", "property management"), ["real_estate_agent", "real_estate_service", "property_management"]),
    (("financ", "mortgage", "bank"), ["financial_service", "mortgage_broker", "financial_advising", "bank_or_credit_union"]),
    (("hotel", "motel", "hospitality", "lodging"), ["hotel", "motel", "lodging"]),
    (("plumb",), ["plumbing"]),
    (("electrician", "electrical"), ["electrician"]),
    (("hvac", "heating", "air condition"), ["hvac_service"]),
    (("construction", "contractor", "builder", "roofing"), ["building_or_construction_service", "contractor", "roofing"]),
    (("engineer",), ["engineering_service"]),
    (("software", "it service", "technology"), ["software_development", "it_service_and_computer_repair"]),
    (("marketing", "advertising"), ["marketing_agency", "advertising_agency"]),
    (("child care", "daycare", "preschool"), ["child_care_and_day_care", "preschool"]),
    (("tutor", "education", "school"), ["tutoring_service", "specialty_school"]),
    (("grocery", "supermarket"), ["grocery_store"]),
    (("cloth", "apparel", "boutique"), ["fashion_and_apparel_store"]),
    (("jewel",), ["jewelry_store"]),
    (("furniture",), ["furniture_store"]),
    (("liquor", "wine"), ["liquor_store"]),
    (("pet",), ["pet_store"]),
    (("clean", "janitor", "laundr"), ["cleaning_service", "laundry_service", "dry_cleaning"]),
]
# "Indian restaurants" -> primary category indian_restaurant; "Halal grocery" ->
# the word in the business name.
QUALIFIED = {"restaurant", "diner", "eatery", "fast food", "bakery", "bakeries", "grocery", "supermarket"}

# A "website" that isn't the business's own.
BAD_WEBSITE_HOSTS = (
    "bit.ly", "t.co", "goo.gl", "ow.ly", "tinyurl.com", "linktr.ee", "facebook.com", "instagram.com",
    "yelp.com", "twitter.com", "x.com", "tiktok.com", "youtube.com", "google.com",
)
# A country-code domain that isn't .us (an email for a US business on .my, .uk ...).
FOREIGN_EMAIL = re.compile(r"\.(?!us$)[a-z]{2}$")
EXPLORER_URL = "https://explore.overturemaps.org/#17/{lat:.5f}/{lon:.5f}"

_release_cache: tuple[float, str] | None = None
# Discovery runs several searches at once, but each DuckDB query holds memory and
# the task is small, so only a couple read Overture at the same time.
MAX_CONCURRENT_QUERIES = 2
_query_slots = threading.BoundedSemaphore(MAX_CONCURRENT_QUERIES)


def category_filter(category: str) -> tuple[list[str], Optional[str]]:
    """``(category names, qualifier)`` for an industry/specialty. The qualifier
    is a leading cuisine or diet word ("Indian" in "Indian restaurants"). An
    unknown industry gives no names: it is then matched by its main word."""
    lowered = category.lower()
    for keywords, terms in CATEGORY_TERMS:
        hit = next((k for k in keywords if re.search(rf"\b{re.escape(k)}", lowered)), None)
        if not hit:
            continue
        qualifier = None
        words = lowered.split(hit)[0].strip().split()
        if words and hit in QUALIFIED:
            word = re.sub(r"[^a-z]", "", words[-1])
            qualifier = word if len(word) > 2 else None
        return terms, qualifier
    return [], None


def _stem(category: str) -> str:
    words = [w for w in re.findall(r"[a-z]{4,}", category.lower()) if w not in {"and", "services", "stores", "shops"}]
    return re.sub(r"[^a-z0-9]", "", (words[0].rstrip("s") if words else category.lower())[:20])


def latest_release() -> str:
    """The newest Overture release, looked up in the public bucket (cached)."""
    global _release_cache
    now = time.monotonic()
    if _release_cache and now - _release_cache[0] < RELEASE_CACHE_SECONDS:
        return _release_cache[1]
    release = FALLBACK_RELEASE
    try:
        response = requests.get(
            f"https://{BUCKET}.s3.amazonaws.com/",
            params={"list-type": "2", "prefix": "release/", "delimiter": "/"},
            timeout=10,
        )
        response.raise_for_status()
        names = re.findall(r"<Prefix>release/([0-9][^<]*)/</Prefix>", response.text)
        if names:
            release = max(names)
    except requests.RequestException as exc:
        logger.warning("[Overture] could not look up the newest release, using %s: %s", FALLBACK_RELEASE, exc)
    _release_cache = (now, release)
    return release


def places_path() -> str:
    settings = get_settings()
    if settings.OVERTURE_PLACES_PATH:
        return settings.OVERTURE_PLACES_PATH
    release = settings.OVERTURE_RELEASE or latest_release()
    return f"s3://{BUCKET}/release/{release}/theme=places/type=place/*"


def _connect(path: str):
    import duckdb

    con = duckdb.connect()
    con.execute("SET memory_limit='512MB'")
    con.execute("SET threads=2")
    con.execute("SET enable_progress_bar=false")  # it would print into the service logs
    if path.startswith("s3://"):
        try:
            con.execute("LOAD httpfs")
        except Exception:  # not installed yet: needs internet once
            con.execute("INSTALL httpfs")
            con.execute("LOAD httpfs")
        con.execute("SET s3_region='us-west-2'")
    return con


def clean_website(url: Optional[str]) -> Optional[str]:
    """The business's own website without tracking parameters, or ``None``."""
    url = (url or "").strip()
    if not url:
        return None
    if "//" not in url:
        url = f"http://{url}"
    parts = urlsplit(url)
    host = parts.netloc.lower().removeprefix("www.")
    if not host or any(host == d or host.endswith(f".{d}") for d in BAD_WEBSITE_HOSTS):
        return None
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if not k.lower().startswith(("utm_", "y_source"))])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def clean_email(email: Optional[str], us_only: bool) -> Optional[str]:
    email = (email or "").strip().lower()
    if "@" not in email:
        return None
    if us_only and FOREIGN_EMAIL.search(email):
        return None
    return email


def _address(item: Optional[dict[str, Any]]) -> Optional[str]:
    if not item:
        return None
    state_zip = " ".join(p for p in (item.get("region"), item.get("postcode")) if p)
    return ", ".join(p for p in (item.get("freeform"), item.get("locality"), state_zip) if p) or None


def search_overture(
    category: str, place: str, country: str = "", limit: int = 100
) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Businesses for ``category`` in the city or ZIP code ``place``, those with
    the most contact details first."""
    settings = get_settings()
    count_call("directory_pages")
    try:
        bounds = place_bounds(place)
    except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
        return [], f"Nominatim lookup failed: {exc}"
    if bounds is None:
        return [], None
    south, west, north, east = bounds
    if north - south > settings.OVERTURE_MAX_SPAN_DEGREES or east - west > settings.OVERTURE_MAX_SPAN_DEGREES:
        logger.info("[Overture] %r is too large an area for one search; skipped", place)
        return [], None

    terms, qualifier = category_filter(category)
    labels = "list_concat(coalesce(taxonomy.hierarchy, []), [taxonomy.primary, basic_category])"
    where = [
        "bbox.xmin >= ? AND bbox.xmax <= ? AND bbox.ymin >= ? AND bbox.ymax <= ?",
        "coalesce(operating_status, '') <> 'permanently_closed'",
        "confidence >= ?",
        "coalesce(len(phones), 0) + coalesce(len(websites), 0) + coalesce(len(emails), 0) > 0",
    ]
    params: list[Any] = [west, east, south, north, settings.OVERTURE_MIN_CONFIDENCE]
    city = place.split(",")[0].strip()
    if city.isdigit():
        where.append("addresses[1].postcode LIKE ?")
        params.append(f"{city[:5]}%")
    else:
        where.append("lower(addresses[1].locality) = ?")
        params.append(city.lower())
    if terms:
        where.append(f"list_has_any({labels}, ?)")
        params.append(terms)
        if qualifier:
            where.append(f"(list_contains({labels}, ?) OR lower(names.primary) LIKE ?)")
            params += [f"{qualifier}_restaurant", f"%{qualifier}%"]
    else:
        where.append(f"len(list_filter({labels}, lambda x: x ILIKE ?)) > 0")
        params.append(f"%{_stem(category)}%")
    sql = f"""
        SELECT names.primary, phones[1], websites[1], emails[1], addresses[1], confidence, id,
               taxonomy.primary, (bbox.xmin + bbox.xmax) / 2, (bbox.ymin + bbox.ymax) / 2
        FROM read_parquet(?, hive_partitioning = 1)
        WHERE {' AND '.join(where)}
        ORDER BY (coalesce(len(phones), 0) > 0)::INT + (coalesce(len(websites), 0) > 0)::INT
                 + (coalesce(len(emails), 0) > 0)::INT DESC, confidence DESC
        LIMIT {int(limit) * 2}
    """
    path = places_path()
    try:
        with _query_slots:
            con = _connect(path)
            try:
                rows = con.execute(sql, [path, *params]).fetchall()
            finally:
                con.close()
    except Exception as exc:  # DuckDB, network or schema problems must not fail the run
        return [], f"Overture query failed: {str(exc)[:200]}"

    us_only = not country or country.strip().lower() in US_COUNTRIES
    businesses = []
    for name, phone, website, email, address, confidence, place_id, primary, lon, lat in rows:
        website, email = clean_website(website), clean_email(email, us_only)
        if not (phone or website or email) or not (name or "").strip():
            continue
        businesses.append({
            "name": name.strip(),
            "phone": phone,
            "email": email,
            "website": website,
            "address": _address(address),
            "map_url": EXPLORER_URL.format(lat=lat, lon=lon),
            "types": [primary] if primary else [],
            "confidence": confidence,
            "id": place_id,
        })
    logger.info("[Overture] %r in %r: %d businesses", category, place, len(businesses))
    return businesses[:limit], None
