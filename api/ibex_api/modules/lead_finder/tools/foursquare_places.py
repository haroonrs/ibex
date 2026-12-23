"""Free business discovery from Foursquare Open Source Places (FSQ OS Places,
Apache 2.0): 100M+ places, read through Foursquare's Iceberg catalog with
DuckDB. The catalog needs a free access token from the Foursquare Places Portal
(``FOURSQUARE_PLACES_TOKEN``); without one this source does nothing.

A whole city is read once (about 45 seconds, tens of thousands of rows) and kept
for ``FOURSQUARE_CACHE_SECONDS``, so every industry searched in that city after
the first is instant. Closed, duplicate and flagged places, places with no phone,
website or email, and places not refreshed for ``FOURSQUARE_MAX_AGE_DAYS`` are
dropped. United States only for now (its region codes are state abbreviations).
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Optional

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.tools.overture_places import US_COUNTRIES, clean_email, clean_website
from ibex_api.modules.lead_finder.usage import count_call

logger = logging.getLogger(__name__)

TABLE = "fsq.datasets.places_os"
PLACE_URL = "https://foursquare.com/v/{id}"
MAX_CACHED_CITIES = 4
BAD_FLAGS = ["closed", "duplicate", "delete", "doesnt_exist", "privatevenue", "inappropriate"]

US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "district of columbia": "DC", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA",
    "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT",
    "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}

# Industry keywords -> pieces of Foursquare's category labels ("Dining and
# Drinking > Restaurant > Fast Food Restaurant"), matched in lower case against
# all of a place's labels. The first keyword found in the category wins, so the
# more specific ones come first.
CATEGORY_LABELS: list[tuple[tuple[str, ...], list[str]]] = [
    (("orthodont", "dentist", "dental", "oral surg", "endodont"), ["health and medicine > dentist"]),
    (("chiropract",), ["chiropractor"]),
    (("veterinar", "animal hospital"), ["veterinar"]),
    (("pharmac", "drugstore"), ["pharmacy"]),
    (("urgent care", "clinic", "medical", "imaging", "dialysis"), ["urgent care", "medical center"]),
    (("doctor", "physician", "dermatolog", "pediatric"), ["health and medicine > physician", "doctor"]),
    (("coffee", "café", "cafe"), ["cafe, coffee, and tea house"]),
    (("bubble tea", "juice"), ["bubble tea", "juice"]),
    (("ice cream",), ["ice cream"]),
    (("bakery", "bakeries", "donut", "dessert", "sweet"), ["dining and drinking > bakery", "dessert shop"]),
    (("food truck", "fast food"), ["food truck", "fast food restaurant"]),
    (("restaurant", "diner", "eatery"), ["dining and drinking > restaurant"]),
    (("bar", "pub", "brewer"), ["dining and drinking > bar"]),
    (("barber",), ["barbershop"]),
    (("hair",), ["hair salon", "barbershop"]),
    (("nail", "lash", "brow", "threading", "tanning", "med spa", "beauty", "salon", "spa"),
     ["health and beauty service", "nail salon"]),
    (("yoga", "pilates", "crossfit", "gym", "fitness"), ["gym and studio"]),
    (("martial",), ["martial arts"]),
    (("dance",), ["dance"]),
    (("tire",), ["tire"]),
    (("car wash",), ["car wash"]),
    (("auto", "body shop", "oil change", "mechanic"), ["automotive service"]),
    (("attorney", "lawyer", "law firm", "legal"), ["legal service"]),
    (("account", "bookkeep", "cpa", "tax"), ["accountant", "tax", "bookkeep"]),
    (("insurance",), ["insurance agency"]),
    (("real estate", "realtor", "property management"), ["real estate service"]),
    (("financ", "mortgage", "bank"), ["financial service"]),
    (("hotel", "motel", "hospitality", "lodging"), ["lodging"]),
    (("plumb", "electrician", "electrical", "hvac", "heating", "air condition", "construction", "contractor",
      "builder", "roofing"), ["home improvement service", "construction"]),
    (("engineer",), ["engineer"]),
    (("software", "it service", "technology"), ["technology business", "computer repair service"]),
    (("marketing", "advertising"), ["advertising agency"]),
    (("child care", "daycare", "preschool"), ["child care service", "preschool"]),
    (("tutor", "education", "school"), ["community and government > education"]),
    (("grocery", "supermarket"), ["grocery", "supermarket"]),
    (("cloth", "apparel", "boutique"), ["fashion retail"]),
    (("jewel",), ["jewelry"]),
    (("furniture",), ["furniture and home store"]),
    (("liquor", "wine"), ["liquor store", "wine"]),
    (("pet",), ["pet store", "pet service"]),
    (("clean", "janitor", "laundr"), ["cleaning service", "laundry", "dry cleaner"]),
]
QUALIFIED = {"restaurant", "diner", "eatery", "fast food", "bakery", "bakeries", "grocery", "supermarket"}

_slot = threading.BoundedSemaphore(1)  # one city read at a time: it is heavy
_cache: dict[tuple, tuple[float, list[dict[str, Any]]]] = {}
_locks: dict[tuple, threading.Lock] = {}
_guard = threading.Lock()
_warned_no_token = False


def category_filter(category: str) -> tuple[list[str], Optional[str]]:
    """``(label pieces, qualifier)``; the qualifier is a leading cuisine or diet
    word ("Indian" in "Indian restaurants"). An unknown industry has no pieces and
    is matched by its main word instead."""
    lowered = category.lower()
    for keywords, labels in CATEGORY_LABELS:
        hit = next((k for k in keywords if re.search(rf"\b{re.escape(k)}", lowered)), None)
        if not hit:
            continue
        qualifier = None
        words = lowered.split(hit)[0].strip().split()
        if words and hit in QUALIFIED:
            word = re.sub(r"[^a-z]", "", words[-1])
            qualifier = word if len(word) > 2 else None
        return labels, qualifier
    return [], None


def _stem(category: str) -> str:
    words = [w for w in re.findall(r"[a-z]{4,}", category.lower()) if w not in {"and", "services", "stores", "shops"}]
    return re.sub(r"[^a-z0-9]", "", (words[0].rstrip("s") if words else category.lower())[:20])


def state_code(region: str) -> Optional[str]:
    region = (region or "").strip()
    if len(region) == 2 and region.upper() in US_STATES.values():
        return region.upper()
    return US_STATES.get(region.lower())


def city_query(city: str, region: Optional[str], postcode: Optional[str]) -> tuple[str, list[Any]]:
    """SQL and parameters reading every usable place of a city (or ZIP code)."""
    settings = get_settings()
    where = [
        "country = 'US'",
        "date_closed IS NULL",
        f"NOT list_has_any(coalesce(unresolved_flags, []), {BAD_FLAGS!r})",
        "(coalesce(tel, '') <> '' OR coalesce(website, '') <> '' OR coalesce(email, '') <> '')",
    ]
    params: list[Any] = []
    if postcode:
        where.append("postcode LIKE ?")
        params.append(f"{postcode[:5]}%")
    else:
        where += ["region = ?", "lower(locality) = ?"]
        params += [region, city.lower()]
    if settings.FOURSQUARE_MAX_AGE_DAYS > 0:
        where.append("try_cast(date_refreshed AS DATE) >= current_date - to_days(?)")
        params.append(int(settings.FOURSQUARE_MAX_AGE_DAYS))
    sql = f"""
        SELECT fsq_place_id, name, tel, website, email, address, locality, region, postcode, date_refreshed,
               array_to_string(fsq_category_labels, ' | ') AS labels
        FROM {TABLE}
        WHERE {' AND '.join(where)}
    """
    return sql, params


def _connect(token: str):
    import duckdb

    settings = get_settings()
    con = duckdb.connect()
    con.execute("SET memory_limit='512MB'")
    con.execute("SET threads=2")
    con.execute("SET enable_progress_bar=false")
    for ext in ("httpfs", "avro", "iceberg"):
        try:
            con.execute(f"LOAD {ext}")
        except Exception:  # not installed yet: needs internet once
            con.execute(f"INSTALL {ext}")
            con.execute(f"LOAD {ext}")
    con.execute("CREATE SECRET fsq (TYPE iceberg, TOKEN ?)", [token])
    con.execute(
        "ATTACH 'places' AS fsq (TYPE iceberg, ENDPOINT ?, SECRET fsq)", [settings.FOURSQUARE_CATALOG_URL]
    )
    return con


def _read_city(token: str, city: str, region: Optional[str], postcode: Optional[str]) -> list[dict[str, Any]]:
    sql, params = city_query(city, region, postcode)
    con = _connect(token)
    try:
        cursor = con.execute(sql, params)
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]
    finally:
        con.close()


def _city_rows(token: str, city: str, region: Optional[str], postcode: Optional[str]) -> list[dict[str, Any]]:
    """The city's usable places, read once and kept for a while. Searches for the
    same city started at the same time wait for the one read."""
    settings = get_settings()
    key = (postcode[:5] if postcode else city.lower(), region)
    with _guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        cached = _cache.get(key)
        if cached and time.monotonic() - cached[0] < settings.FOURSQUARE_CACHE_SECONDS:
            return cached[1]
        count_call("directory_pages")
        started = time.monotonic()
        with _slot:
            rows = _read_city(token, city, region, postcode)
        logger.info("[Foursquare] read %d places for %s in %.0fs", len(rows), key[0], time.monotonic() - started)
        with _guard:
            _cache[key] = (time.monotonic(), rows)
            while len(_cache) > MAX_CACHED_CITIES:
                _cache.pop(min(_cache, key=lambda k: _cache[k][0]))
        return rows


def _address(row: dict[str, Any]) -> Optional[str]:
    state_zip = " ".join(p for p in (row.get("region"), row.get("postcode")) if p)
    return ", ".join(p for p in (row.get("address"), row.get("locality"), state_zip) if p) or None


def search_foursquare(
    category: str, place: str, country: str = "", region: str = "", limit: int = 100
) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Businesses for ``category`` in the city or ZIP code ``place`` (US only),
    those with the most contact details first."""
    global _warned_no_token
    settings = get_settings()
    token = (settings.FOURSQUARE_PLACES_TOKEN or "").strip()
    if not token:
        if not _warned_no_token:
            logger.warning("[Foursquare] FOURSQUARE_PLACES_TOKEN is not set; skipping Foursquare")
            _warned_no_token = True
        return [], None
    if country and country.strip().lower() not in US_COUNTRIES:
        return [], None
    city = place.split(",")[0].strip()
    if not region and "," in place:
        region = place.split(",")[1].strip()
    code = state_code(region)
    postcode = city if city.isdigit() else None
    if not city or (not postcode and not code):
        return [], None  # a state or country: no city to read
    try:
        rows = _city_rows(token, city, code, postcode)
    except Exception as exc:  # DuckDB, network or token problems must not fail the run
        return [], f"Foursquare query failed: {str(exc).replace(token, '<token>')[:200]}"

    terms, qualifier = category_filter(category)
    stem = None if terms else _stem(category)
    businesses = []
    for row in rows:
        labels = (row.get("labels") or "").lower()
        name = (row.get("name") or "").strip()
        if not name:
            continue
        if terms:
            if not any(t in labels for t in terms):
                continue
            if qualifier and f"{qualifier} restaurant" not in labels and qualifier not in name.lower():
                continue
        elif stem not in labels and stem not in name.lower():
            continue
        phone = (row.get("tel") or "").strip() or None
        website = clean_website(row.get("website"))
        email = clean_email(row.get("email"), us_only=True)
        if not (phone or website or email):
            continue
        businesses.append({
            "name": name,
            "phone": phone,
            "email": email,
            "website": website,
            "address": _address(row),
            "map_url": PLACE_URL.format(id=row["fsq_place_id"]),
            "types": [labels.split(" | ")[0].split(" > ")[-1].title()] if labels else [],
            "refreshed": row.get("date_refreshed") or "",
            "id": row["fsq_place_id"],
        })
    # Most contact details first, then the most recently refreshed.
    businesses.sort(key=lambda b: b["refreshed"], reverse=True)
    businesses.sort(key=lambda b: sum(bool(b[k]) for k in ("phone", "email", "website")), reverse=True)  # stable
    logger.info("[Foursquare] %r in %r: %d businesses", category, place, len(businesses))
    return businesses[:limit], None
