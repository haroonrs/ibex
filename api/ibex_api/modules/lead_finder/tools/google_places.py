"""Business discovery from the Google Places API (New) Text Search.

Paid (list price about $0.035 per request that returns phone and website, with
1,000 free per month) and used only when a run asks for the ``google_places``
provider. One search returns at most 20 places per page and 60 per query, so
a big area is covered by searching several small ``rectangle`` cells.

Every request is counted against the run and refused once
``GOOGLE_PLACES_MAX_REQUESTS_PER_RUN`` is reached, so a run can never spend more
than that. The API key travels in a header, never in a URL or an error message.

Everything that comes back (name, address, phone, website, rating, review count,
Maps link, status, types) is kept on the lead and sent on to the Lead Hub: the
owner decided to store it all.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Optional

import requests

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.usage import effective_limit, release_call, reserve_call

logger = logging.getLogger(__name__)

SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PAGE_SIZE = 20  # Google's maximum per page
MAX_PAGES = 3  # one query returns at most 60 places
# Phone, website, rating and review count are all in the Enterprise tier, so
# asking for them together costs the same as asking for phone and website alone.
# Review texts are a higher "Atmosphere" tier and are not requested.
FIELD_MASK = ",".join([
    "places.id",
    "places.displayName",
    "places.formattedAddress",
    "places.nationalPhoneNumber",
    "places.websiteUri",
    "places.rating",
    "places.userRatingCount",
    "places.googleMapsUri",
    "places.businessStatus",
    "places.types",
    "nextPageToken",
])

# Temporary Google errors worth another try, and the wait before each retry.
RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_DELAYS = (1.0, 2.0)

# south, west, north, east in degrees
Rectangle = tuple[float, float, float, float]

# Start of the error returned once a run has used its request allowance; callers
# treat it as "stopped by the limit", not as a Google failure.
LIMIT_REACHED = "Google Places request limit reached"


def grid_cells(bounds: Rectangle, cell_km: float = 6.0, max_cells: int = 25) -> list[Rectangle]:
    """Split a ``(south, west, north, east)`` box into map cells of about
    ``cell_km`` a side, so each search stays under Google's 60-result limit.
    Cells never exceed ``max_cells`` (they grow instead) and overlap by 5% so
    nothing on a border is missed; repeats are removed by place ID later."""
    south, west, north, east = bounds
    height_km = max((north - south) * 111.0, 0.001)
    width_km = max((east - west) * 111.0 * math.cos(math.radians((north + south) / 2)), 0.001)
    rows = max(1, math.ceil(height_km / max(cell_km, 0.5)))
    cols = max(1, math.ceil(width_km / max(cell_km, 0.5)))
    while rows * cols > max(1, max_cells):
        if rows >= cols and rows > 1:
            rows -= 1
        elif cols > 1:
            cols -= 1
        else:
            break
    lat_step, lon_step = (north - south) / rows, (east - west) / cols
    cells = []
    for r in range(rows):
        for c in range(cols):
            cells.append((
                round(max(south, south + r * lat_step - lat_step * 0.05), 5),
                round(max(west, west + c * lon_step - lon_step * 0.05), 5),
                round(min(north, south + (r + 1) * lat_step + lat_step * 0.05), 5),
                round(min(east, west + (c + 1) * lon_step + lon_step * 0.05), 5),
            ))
    return cells


def _error_message(response: requests.Response) -> str:
    try:
        detail = (response.json().get("error") or {}).get("message")
    except ValueError:
        detail = None
    return f"Google Places returned HTTP {response.status_code}: {detail or response.reason or 'no details'}"


def search_google_places(
    text_query: str,
    rectangle: Optional[Rectangle] = None,
    page_token: Optional[str] = None,
) -> tuple[list[dict[str, Any]], Optional[str], Optional[str]]:
    """One page of places for ``text_query`` (e.g. "dentist in McKinney, Texas").

    Returns ``(businesses, next_page_token, error)``. ``rectangle`` limits
    results to that area. Pass the previous call's ``next_page_token`` (and the
    same query and rectangle) to get the next page. Never raises: a missing key,
    the spending cap or a Google error comes back as ``error``.
    """
    settings = get_settings()
    if not settings.GOOGLE_PLACES_API_KEY:
        return [], None, "GOOGLE_PLACES_API_KEY is not set"
    limit = effective_limit("google_places_requests", settings.GOOGLE_PLACES_MAX_REQUESTS_PER_RUN)
    if not reserve_call("google_places_requests", limit):
        return [], None, f"{LIMIT_REACHED} ({limit} per run)"

    body: dict[str, Any] = {"textQuery": text_query, "pageSize": PAGE_SIZE, "languageCode": "en"}
    if rectangle:
        south, west, north, east = rectangle
        body["locationRestriction"] = {
            "rectangle": {
                "low": {"latitude": south, "longitude": west},
                "high": {"latitude": north, "longitude": east},
            }
        }
    if page_token:
        body["pageToken"] = page_token

    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            response = requests.post(
                SEARCH_URL,
                json=body,
                headers={"X-Goog-Api-Key": settings.GOOGLE_PLACES_API_KEY, "X-Goog-FieldMask": FIELD_MASK},
                timeout=settings.SEARCH_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            # No answer: Google may still have counted it, so it stays counted.
            return [], None, f"Google Places request failed: {exc.__class__.__name__}"
        if response.status_code in RETRY_STATUSES and attempt < len(RETRY_DELAYS):
            logger.warning("[Google Places] HTTP %d, retrying in %.0fs", response.status_code, RETRY_DELAYS[attempt])
            time.sleep(RETRY_DELAYS[attempt])
            continue
        break
    if response.status_code != 200:
        # An error response is not billed, so it doesn't count as spend or toward the limit.
        release_call("google_places_requests")
        return [], None, _error_message(response)

    payload = response.json()
    businesses = []
    for place in payload.get("places", []):
        name = (place.get("displayName") or {}).get("text")
        if not name:
            continue
        businesses.append({
            "name": name,
            "address": place.get("formattedAddress"),
            "phone": place.get("nationalPhoneNumber"),
            "website": place.get("websiteUri"),
            "rating": place.get("rating"),
            "review_count": place.get("userRatingCount"),
            "place_id": place.get("id"),
            "maps_url": place.get("googleMapsUri"),
            "business_status": place.get("businessStatus"),
            "types": place.get("types") or [],
        })
    logger.info("[Google Places] %r: %d places", text_query, len(businesses))
    return businesses, payload.get("nextPageToken"), None
