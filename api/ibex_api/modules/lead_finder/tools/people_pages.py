"""The text of a business's team / about page, so the lead extractor can name
the owner or decision makers (individual leads) from the business's own site.
Trafilatura keeps the page's main text and drops menus, footers and scripts,
which keeps the model's input (and token cost) small."""

from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from ibex_api.modules.lead_finder.tools.scraping import fetch_with_fallback

# Pages that usually name people; earlier patterns are better bets than "about".
PEOPLE_LINKS = [
    re.compile(r"team|staff|leadership|management|our-?people|meet", re.I),
    re.compile(r"doctors?|dentists?|physicians?|providers|attorneys|lawyers|agents|stylists|owner|founder", re.I),
    re.compile(r"about|who-?we-?are|our-?story", re.I),
]
MAX_TEXT_CHARS = 1500


def _host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def people_links(html: str, page_url: str) -> list[str]:
    """Same-site links to team/about pages, best bets first."""
    soup = BeautifulSoup(html, "html.parser")
    ranked: list[tuple[int, str]] = []
    for a in soup.find_all("a", href=True):
        url = urljoin(page_url, a["href"]).split("#")[0]
        if _host(url) != _host(page_url) or url.rstrip("/") == page_url.rstrip("/"):
            continue
        label = f"{urlparse(url).path} {a.get_text(' ', strip=True)}"
        rank = next((i for i, pattern in enumerate(PEOPLE_LINKS) if pattern.search(label)), None)
        if rank is not None:
            ranked.append((rank, url))
    return list(dict.fromkeys(url for _, url in sorted(ranked, key=lambda item: item[0])))


def main_text(html: str) -> str:
    import trafilatura

    text = trafilatura.extract(html, favor_recall=True, include_tables=True, include_comments=False) or ""
    return " ".join(text.split())


def people_page(website: str, max_pages: int = 2) -> Optional[dict[str, Any]]:
    """``{"url", "people_text"}`` for the first team/about page with text."""
    home = fetch_with_fallback(website)
    if not home.success or not home.html:
        return None
    for url in people_links(home.html, website)[:max_pages]:
        page = fetch_with_fallback(url)
        if not page.success or not page.html:
            continue
        text = main_text(page.html)
        if len(text) >= 80:
            return {"url": url, "people_text": text[:MAX_TEXT_CHARS]}
    return None
