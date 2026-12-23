"""Free business discovery from OpenStreetMap: the city is found with
Nominatim, then Overpass returns the businesses tagged for the industry inside
it, with whatever phone, email, website and address mappers recorded. Coverage
is uneven (thin in many US suburbs, good in much of Europe and Asia), so this
supplements Yellow Pages rather than replacing it. Works worldwide, no key.

Both public services ask for an identifying User-Agent and light use
(Nominatim: one request per second). ``NOMINATIM_URL`` / ``OVERPASS_URLS``
can point at self-hosted instances.
"""

from __future__ import annotations

from functools import lru_cache
import logging
import re
import threading
import time
from typing import Any, Optional

from urllib.parse import urlparse

import requests

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.usage import count_call

logger = logging.getLogger(__name__)

# Industry keywords -> OSM tag filters. The first keyword found in the
# category wins, so the more specific ones come first.
CATEGORY_TAGS: list[tuple[tuple[str, ...], list[str]]] = [
    (("orthodont", "dentist", "dental", "oral surg", "endodont"), ['"amenity"="dentist"', '"healthcare"="dentist"']),
    (("chiropract",), ['"healthcare"="chiropractor"', '"healthcare:speciality"~"chiropractic"']),
    (("veterinar", "animal hospital"), ['"amenity"="veterinary"']),
    (("pharmac", "drugstore"), ['"amenity"="pharmacy"']),
    (("urgent care", "clinic", "medical", "imaging", "dialysis"), ['"amenity"="clinic"', '"amenity"="doctors"', '"healthcare"="clinic"']),
    (("doctor", "physician", "dermatolog", "pediatric"), ['"amenity"="doctors"', '"healthcare"="doctor"']),
    (("coffee", "café", "cafe"), ['"amenity"="cafe"']),
    (("bubble tea", "juice"), ['"amenity"="cafe"', '"shop"="beverages"']),
    (("ice cream",), ['"amenity"="ice_cream"']),
    (("bakery", "bakeries", "donut", "dessert", "sweet"), ['"shop"="bakery"', '"shop"="pastry"', '"shop"="confectionery"']),
    (("cater",), ['"craft"="caterer"']),
    (("food truck", "fast food"), ['"amenity"="fast_food"']),
    (("restaurant", "diner", "eatery"), ['"amenity"="restaurant"', '"amenity"="fast_food"']),
    (("bar", "pub", "brewer"), ['"amenity"="bar"', '"amenity"="pub"', '"craft"="brewery"']),
    (("barber",), ['"shop"="hairdresser"']),
    (("hair",), ['"shop"="hairdresser"']),
    (("nail", "lash", "brow", "threading", "tanning", "med spa", "beauty", "salon", "spa"), ['"shop"="beauty"', '"leisure"="spa"', '"shop"="hairdresser"']),
    (("yoga", "pilates", "crossfit", "gym", "fitness"), ['"leisure"="fitness_centre"', '"leisure"="sports_centre"']),
    (("martial",), ['"sport"~"martial_arts|karate|taekwondo|judo"']),
    (("dance",), ['"leisure"="dance"']),
    (("tire",), ['"shop"="tyres"']),
    (("car wash",), ['"amenity"="car_wash"']),
    (("car dealer", "dealership", "used car"), ['"shop"="car"']),
    (("auto", "body shop", "oil change", "mechanic"), ['"shop"="car_repair"']),
    (("attorney", "lawyer", "law firm", "legal"), ['"office"="lawyer"']),
    (("account", "bookkeep", "cpa", "tax"), ['"office"="accountant"', '"office"="tax_advisor"']),
    (("insurance",), ['"office"="insurance"']),
    (("real estate", "realtor", "property management"), ['"office"="estate_agent"', '"office"="property_management"']),
    (("financ", "mortgage", "bank"), ['"office"="financial"', '"office"="financial_advisor"', '"amenity"="bank"']),
    (("hotel", "motel", "hospitality", "lodging"), ['"tourism"="hotel"', '"tourism"="motel"', '"tourism"="guest_house"']),
    (("plumb",), ['"craft"="plumber"']),
    (("electrician", "electrical"), ['"craft"="electrician"']),
    (("hvac", "heating", "air condition"), ['"craft"="hvac"']),
    (("construction", "contractor", "builder", "roofing"), ['"craft"="builder"', '"office"="construction_company"', '"craft"="roofer"']),
    (("engineer",), ['"office"="engineer"']),
    (("software", "it service", "technology"), ['"office"="it"', '"office"="software"']),
    (("marketing", "advertising"), ['"office"="advertising_agency"', '"office"="marketing"']),
    (("child care", "daycare", "preschool"), ['"amenity"="childcare"', '"amenity"="kindergarten"']),
    (("tutor", "education", "school"), ['"amenity"="school"', '"office"="educational_institution"', '"amenity"="language_school"']),
    (("grocery", "supermarket"), ['"shop"="supermarket"', '"shop"="convenience"', '"shop"="greengrocer"']),
    (("cloth", "apparel", "boutique"), ['"shop"="clothes"', '"shop"="boutique"']),
    (("jewel",), ['"shop"="jewelry"']),
    (("furniture",), ['"shop"="furniture"']),
    (("cell phone", "mobile phone"), ['"shop"="mobile_phone"']),
    (("electronic",), ['"shop"="electronics"']),
    (("liquor", "wine"), ['"shop"="alcohol"', '"shop"="wine"']),
    (("smoke", "tobacco", "vape"), ['"shop"="tobacco"', '"shop"="e-cigarette"']),
    (("gift",), ['"shop"="gift"']),
    (("pet",), ['"shop"="pet"']),
    (("clean", "janitor", "laundr"), ['"shop"="dry_cleaning"', '"shop"="laundry"', '"office"="cleaning"']),
]
# "Indian restaurants" -> cuisine "indian"; "Halal grocery" -> diet:halal.
DIET_WORDS = {"halal", "kosher", "vegan", "vegetarian"}
# Food categories where a leading word is a cuisine or diet.
CUISINE_QUALIFIED = {"restaurant", "grocery", "supermarket", "cater", "sweet", "bakery", "food truck", "fast food"}
CONTACT_TAGS = ("phone", "contact:phone", "email", "contact:email", "website", "contact:website", "url")
OVERPASS_COOLDOWN_SECONDS = 300
_overpass_down_until = 0.0
_nominatim_lock = threading.Lock()
_last_nominatim_call = 0.0


def _headers() -> dict[str, str]:
    return {"User-Agent": get_settings().OSM_USER_AGENT}


def _nominatim_search(params: dict[str, Any]) -> list[dict[str, Any]]:
    """One Nominatim search, throttled to its policy of one request per second."""
    global _last_nominatim_call
    settings = get_settings()
    with _nominatim_lock:
        wait = 1.0 - (time.monotonic() - _last_nominatim_call)
        if wait > 0:
            time.sleep(wait)
        _last_nominatim_call = time.monotonic()
        response = requests.get(
            f"{settings.NOMINATIM_URL.rstrip('/')}/search",
            params={**params, "format": "json"},
            headers=_headers(),
            timeout=settings.SEARCH_TIMEOUT_SECONDS,
        )
    response.raise_for_status()
    return response.json()


@lru_cache(maxsize=512)
def area_id(place: str) -> Optional[int]:
    """Overpass area id of a city/state/country name, via Nominatim (cached)."""
    for item in _nominatim_search({"q": place, "limit": 5}):
        # Only boundaries (relations) have an Overpass area.
        if item.get("osm_type") == "relation":
            return 3_600_000_000 + int(item["osm_id"])
    return None


@lru_cache(maxsize=512)
def place_bounds(place: str) -> Optional[tuple[float, float, float, float]]:
    """``(south, west, north, east)`` of a city/area name, via Nominatim (cached)."""
    items = _nominatim_search({"q": place, "limit": 1})
    if not items:
        return None
    south, north, west, east = (float(v) for v in items[0]["boundingbox"])  # Nominatim's order
    return south, west, north, east


def tag_filters(category: str) -> list[str]:
    """Overpass filters for an industry/specialty, e.g. "Indian restaurants" ->
    restaurants with an Indian cuisine tag. Unknown industries match by name."""
    lowered = category.lower()
    for keywords, filters in CATEGORY_TAGS:
        # At a word start, so "carpet" doesn't match "pet".
        hit = next((k for k in keywords if re.search(rf"\b{re.escape(k)}", lowered)), None)
        if not hit:
            continue
        qualifier = lowered.split(hit)[0].strip().split()
        if qualifier and hit in CUISINE_QUALIFIED:
            word = re.sub(r"[^a-z]", "", qualifier[-1])
            # Each filter is wrapped as nwr[...], so a second condition opens
            # with "][" and leaves its closing bracket to the wrapper.
            if word in DIET_WORDS:
                return [f'{f}]["diet:{word}"~"yes|only"' for f in filters]
            if word and len(word) > 2:
                # A cuisine tag, or the word in the name ("Taj Indian Grill").
                return [f'{f}]["cuisine"~"{word}",i' for f in filters] + [f'{f}]["name"~"{word}",i' for f in filters]
        return filters
    words = [w for w in re.findall(r"[a-z]{4,}", lowered) if w not in {"and", "services", "stores", "shops"}]
    stem = re.sub(r"[^a-z0-9 ]", "", (words[0].rstrip("s") if words else lowered)[:20])
    # Any shop, office or craft with the word in its name.
    return [f'"name"~"{stem}",i]["{kind}"' for kind in ("shop", "office", "craft")]


def _first(tags: dict[str, str], *keys: str) -> Optional[str]:
    for key in keys:
        if tags.get(key):
            return tags[key].split(";")[0].strip()
    return None


def _overpass(query: str) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Run a query on the first Overpass server that answers. When none does,
    OpenStreetMap is skipped for a while: discovery waits for its slowest
    source, so retrying busy servers on every query would slow whole runs."""
    global _overpass_down_until
    settings = get_settings()
    if _overpass_down_until > time.monotonic():
        return [], "Overpass servers are busy; skipped for now"
    errors = []
    for url in settings.OVERPASS_URLS:
        try:
            response = requests.post(
                url, data={"data": query}, headers=_headers(), timeout=settings.SEARCH_TIMEOUT_SECONDS
            )
            response.raise_for_status()
            return response.json().get("elements", []), None
        except (requests.RequestException, ValueError) as exc:
            errors.append(f"{urlparse(url).netloc}: {str(exc)[:80]}")
    _overpass_down_until = time.monotonic() + OVERPASS_COOLDOWN_SECONDS
    return [], "Overpass query failed: " + "; ".join(errors)


def search_openstreetmap(category: str, place: str, limit: int = 100) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Businesses for ``category`` inside ``place``, those with a phone, email
    or website first."""
    settings = get_settings()
    count_call("directory_pages")
    try:
        area = area_id(place)
    except (requests.RequestException, ValueError) as exc:
        return [], f"Nominatim lookup failed: {exc}"
    if area is None:
        return [], None
    selectors = "".join(f"nwr[{f}](area.a);" for f in tag_filters(category))
    query = f"[out:json][timeout:15];area({area})->.a;({selectors});out center tags {limit * 2};"
    elements, error = _overpass(query)
    if error:
        return [], error

    businesses = []
    for element in elements:
        tags = element.get("tags") or {}
        if not tags.get("name") or tags.get("disused") or tags.get("abandoned"):
            continue
        street = " ".join(p for p in (tags.get("addr:housenumber"), tags.get("addr:street")) if p)
        locality = ", ".join(p for p in (tags.get("addr:city"), tags.get("addr:state"), tags.get("addr:postcode")) if p)
        businesses.append({
            "name": tags["name"],
            "phone": _first(tags, "phone", "contact:phone", "contact:mobile"),
            "email": _first(tags, "email", "contact:email"),
            "website": _first(tags, "website", "contact:website", "url"),
            "address": ", ".join(p for p in (street, locality) if p) or None,
            "osm_url": f"https://www.openstreetmap.org/{element['type']}/{element['id']}",
            "types": [f"{k}={tags[k]}" for k in ("amenity", "shop", "office", "craft", "healthcare", "cuisine") if tags.get(k)],
        })
    businesses.sort(key=lambda b: -sum(bool(b[k]) for k in ("phone", "email", "website")))
    logger.info("[OpenStreetMap] %r in %r: %d businesses", category, place, len(businesses))
    return businesses[:limit], None
