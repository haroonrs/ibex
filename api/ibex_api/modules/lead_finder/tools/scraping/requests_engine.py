"""Tier 0 (cheapest): a plain HTTP GET. Works for the large majority of small
business marketing sites, which are static/server-rendered. No JS execution,
so it fails (deliberately, by returning success=False) on client-rendered
pages, letting the fallback chain move on to a heavier engine."""

import requests

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.tools.scraping.base import FetchResult

# A current desktop browser's headers: many small-business sites sit behind
# Cloudflare or similar, which turn away obvious bot user agents.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


class RequestsEngine:
    name = "requests"

    def fetch(self, url: str) -> FetchResult:
        timeout = get_settings().SCRAPER_REQUEST_TIMEOUT_SECONDS
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            resp.raise_for_status()
            return FetchResult(url=url, success=True, engine=self.name, html=resp.text)
        except requests.RequestException as exc:
            return FetchResult(url=url, success=False, engine=self.name, error=str(exc))
