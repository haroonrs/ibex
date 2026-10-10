"""Free US business discovery from Yellow Pages search pages: about 30
businesses per page, almost all with a phone number, usually with an address,
categories and the business's own website: the main free source of
phone-qualified businesses.

curl_cffi sends a real browser's TLS fingerprint and headers; a plain
``requests`` call is often blocked.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from config.settings import get_settings
from usage import count_call

logger = logging.getLogger(__name__)

BASE_URL = "https://www.yellowpages.com"
PAGE_SIZE = 30
# A few requests at a time, so the site doesn't start blocking us.
_slots = threading.BoundedSemaphore(2)


def _text(node: Any) -> str:
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""


def parse_results(html: str) -> list[dict[str, Any]]:
    """Businesses on one Yellow Pages search page (organic results only; the
    paid ones at the top are often outside the searched city)."""
    soup = BeautifulSoup(html, "lxml")
    results = soup.select("div.search-results.organic div.result") or soup.select("div.result")
    businesses = []
    for result in results:
        name_link = result.select_one("a.business-name")
        name = _text(name_link)
        if not name:
            continue
        website_link = result.select_one("a.track-visit-website")
        website = (website_link.get("href") or "").strip() if website_link else ""
        if not urlparse(website).scheme.startswith("http"):
            website = ""
        street = _text(result.select_one(".street-address"))
        locality = _text(result.select_one(".locality"))
        businesses.append({
            "name": name,
            "phone": _text(result.select_one(".phones")) or None,
            "website": website or None,
            "listing_url": urljoin(BASE_URL, name_link.get("href") or "") if name_link else None,
            "address": ", ".join(part for part in (street, locality) if part) or None,
            "locality": locality or None,
            "categories": [_text(a) for a in result.select(".categories a") if _text(a)],
            "ypid": result.get("data-ypid"),
        })
    return businesses


def search_yellow_pages(
    category: str,
    location: str,
    page: int = 1,
) -> tuple[list[dict[str, Any]], Optional[str]]:
    """One page of businesses for ``category`` in ``location`` (e.g. "Irvine,
    California"), and an error message if the page couldn't be loaded."""
    from curl_cffi import requests as browser_requests

    settings = get_settings()
    with _slots:
        count_call("directory_pages")
        try:
            response = browser_requests.get(
                f"{BASE_URL}/search",
                params={"search_terms": category, "geo_location_terms": location, "page": page},
                impersonate="chrome",
                timeout=settings.SCRAPER_REQUEST_TIMEOUT_SECONDS * 2,
            )
        except Exception as exc:
            return [], f"Yellow Pages request failed: {exc}"
    if response.status_code == 404:
        return [], None  # past the last page
    if response.status_code != 200:
        return [], f"Yellow Pages returned HTTP {response.status_code}"
    businesses = parse_results(response.text)
    logger.info("[Yellow Pages] %r in %r page %d: %d businesses", category, location, page, len(businesses))
    return businesses, None
