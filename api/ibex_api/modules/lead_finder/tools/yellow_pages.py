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

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.usage import count_call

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
    proxy = (settings.YELLOW_PAGES_PROXY_URL or "").strip()
    proxies = {"http": proxy, "https": proxy} if proxy else None
    attempts = max(1, settings.YELLOW_PAGES_PROXY_ATTEMPTS) if proxy else 1
    via = " via proxy" if proxy else ""
    response = None
    with _slots:
        count_call("directory_pages")
        for attempt in range(1, attempts + 1):
            try:
                response = browser_requests.get(
                    f"{BASE_URL}/search",
                    params={"search_terms": category, "geo_location_terms": location, "page": page},
                    impersonate="chrome",
                    timeout=settings.SCRAPER_REQUEST_TIMEOUT_SECONDS * 2,
                    proxies=proxies,
                )
            except Exception as exc:
                # Never let the proxy's credentials reach the logs.
                message = str(exc).replace(proxy, "<proxy>") if proxy else str(exc)
                if attempt == attempts:
                    return [], f"Yellow Pages request failed{via}: {message}"
                continue
            if response.status_code in (403, 429) and attempt < attempts:
                continue  # a rotating proxy usually answers the next try from a new address
            break
    if response.status_code == 404:
        return [], None  # past the last page
    if response.status_code == 407:
        return [], "Yellow Pages proxy rejected the credentials (HTTP 407)"
    if response.status_code != 200:
        return [], f"Yellow Pages returned HTTP {response.status_code}{via}"
    businesses = parse_results(response.text)
    logger.info("[Yellow Pages] %r in %r page %d: %d businesses", category, location, page, len(businesses))
    return businesses, None
