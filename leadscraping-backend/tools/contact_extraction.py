"""Shared contact-extraction logic: pulls emails, phone numbers, and LinkedIn
URLs out of a page's HTML using (in order of confidence) schema.org JSON-LD,
the page footer, and - only if both come up empty - a full-page text/link
scan. Used by tools/contact_scraper.py and V2 enrichment."""

import json
import re
from typing import Any, Dict, List
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

EMAIL_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.[a-zA-Z]{2,24}")
PHONE_RE = re.compile(r"(\+?\d[\d\-.\s()]{7,}\d)")
# "info [at] example [dot] com" / "info(at)example.com"
OBFUSCATED_EMAIL_RE = re.compile(
    r"([a-zA-Z0-9_.+-]+)\s*[\[(]\s*at\s*[\])]\s*([a-zA-Z0-9-]+(?:\s*(?:\.|[\[(]\s*dot\s*[\])])\s*[a-zA-Z0-9-]+)+)",
    re.IGNORECASE,
)
# Addresses that are never a business's contact: image names ("logo@2x.png"),
# placeholders and the site builder's / error tracker's own addresses.
_NOT_EMAIL_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js")
_NOT_CONTACT_DOMAINS = (
    "example.com", "domain.com", "email.com", "yourdomain.com", "sentry.io", "sentry-next.wixpress.com",
    "wixpress.com", "wix.com", "squarespace.com", "godaddy.com", "schema.org", "w3.org",
    # Directories' own addresses on the pages they host for listed businesses.
    "yellowpages.com", "yp.com", "thryv.com", "localsearch.com", "placeweb.site",
)


def clean_email(value: str) -> str | None:
    """A usable contact address, or None for junk the regex also matches."""
    email = value.strip().strip(".,;:'\"<>()[]").lower()
    if email.startswith("mailto:"):
        email = email[7:]
    # mailto: links aren't regex-checked, and some sites mask addresses ("pr***@***.com").
    if email.count("@") != 1 or email.endswith(_NOT_EMAIL_SUFFIXES) or not EMAIL_RE.fullmatch(email):
        return None
    local, domain = email.split("@")
    if not local or "." not in domain or any(domain == d or domain.endswith(f".{d}") for d in _NOT_CONTACT_DOMAINS):
        return None
    if local in {"user", "name", "email", "your-email", "youremail", "you"}:
        return None
    return email


def _decode_cfemail(encoded: str) -> str | None:
    """Cloudflare "email protection" hides addresses as hex XOR-ed with the first byte."""
    try:
        key = int(encoded[:2], 16)
        return "".join(chr(int(encoded[i : i + 2], 16) ^ key) for i in range(2, len(encoded), 2))
    except ValueError:
        return None


def is_linkedin_url(url: str) -> bool:
    host = urlparse(url if "//" in url else f"https://{url}").netloc.lower()
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def find_emails(zone: Any) -> set:
    """Every contact email in a subtree: mailto links, Cloudflare-protected
    addresses, plain text and simple "[at]/[dot]" obfuscation."""
    found = set()
    for a in zone.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            found.add(href.split(":", 1)[1].split("?")[0])
        elif "/cdn-cgi/l/email-protection#" in href:
            found.add(_decode_cfemail(href.rsplit("#", 1)[1]) or "")
    for el in zone.find_all(attrs={"data-cfemail": True}):
        found.add(_decode_cfemail(el["data-cfemail"]) or "")
    text = zone.get_text(separator=" ")
    found.update(EMAIL_RE.findall(text))
    for local, domain in OBFUSCATED_EMAIL_RE.findall(text):
        domain = re.sub(r"\s*(?:\.|[\[(]\s*dot\s*[\])])\s*", ".", domain, flags=re.IGNORECASE)
        found.add(f"{local}@{domain}")
    return {email for email in map(clean_email, found) if email}


def _scan_zone_for_contacts(zone: Any, page_url: str) -> Dict[str, set]:
    """Run mailto/tel/linkedin link extraction plus email/phone regex over one
    subtree (e.g. a <footer>) or a whole page's soup."""
    emails = set()
    phones = set()
    linkedin_urls = set()

    for a in zone.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("tel:"):
            phones.add(href.split(":", 1)[1].strip())
        elif is_linkedin_url(urljoin(page_url, href)):
            linkedin_urls.add(urljoin(page_url, href))

    emails.update(find_emails(zone))
    text = zone.get_text(separator=" ")
    for m in PHONE_RE.findall(text):
        digits = re.sub(r"\D", "", m)
        if 7 <= len(digits) <= 15:
            phones.add(m.strip())

    return {"emails": emails, "phones": phones, "linkedin_urls": linkedin_urls}


def _extract_from_jsonld(soup: BeautifulSoup) -> Dict[str, set]:
    """Pull telephone/email out of schema.org JSON-LD (LocalBusiness/Organization/
    ContactPoint blocks), which many sites embed as exact, machine-readable fields
    separate from the visible page text."""
    emails: set = set()
    phones: set = set()

    def harvest(obj: Any) -> None:
        if isinstance(obj, dict):
            email = obj.get("email")
            if isinstance(email, str) and clean_email(email):
                emails.add(clean_email(email))
            phone = obj.get("telephone")
            if isinstance(phone, str) and phone.strip():
                phones.add(phone.strip())
            for key in ("contactPoint", "@graph"):
                nested = obj.get(key)
                if isinstance(nested, (dict, list)):
                    harvest(nested)
        elif isinstance(obj, list):
            for item in obj:
                harvest(item)

    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            harvest(json.loads(raw))
        except (json.JSONDecodeError, TypeError, ValueError):
            continue

    return {"emails": emails, "phones": phones}


def _find_footer_zones(soup: BeautifulSoup) -> List[Any]:
    zones = list(soup.find_all("footer"))
    seen = {id(z) for z in zones}
    for el in soup.find_all(True):
        if id(el) in seen:
            continue
        el_id = (el.get("id") or "").lower()
        el_class = " ".join(el.get("class") or []).lower()
        if "footer" in el_id or "footer" in el_class:
            zones.append(el)
    return zones


_LINK_KEYWORDS = ("about", "contact", "team", "services", "location")


def extract_contacts(html: str, page_url: str) -> dict:
    """Extract contact details and metadata from a page's raw HTML.

    Returns a dict with: title, emails (set), phones (set), linkedin_urls
    (set), name_hints (list), follow_links (list of same-purpose page URLs
    worth following if this page alone has no contact details).
    """
    soup = BeautifulSoup(html, "html.parser")

    # Structured data and the footer are extracted before scripts/styles are
    # stripped, since JSON-LD lives inside <script> tags.
    jsonld = _extract_from_jsonld(soup)
    footer_zones = _find_footer_zones(soup)

    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    footer = {"emails": set(), "phones": set(), "linkedin_urls": set()}
    for zone in footer_zones:
        zone_contacts = _scan_zone_for_contacts(zone, page_url)
        footer["emails"] |= zone_contacts["emails"]
        footer["phones"] |= zone_contacts["phones"]
        footer["linkedin_urls"] |= zone_contacts["linkedin_urls"]

    # JSON-LD and the footer are high-confidence, targeted sources (structured
    # data, or a site-wide contact block). Only fall back to scanning the whole
    # page's text/links if both come up empty - a broad regex scan over body
    # copy is noisier and more prone to false positives (dates, prices, other
    # people's numbers quoted in blog posts, etc).
    emails = jsonld["emails"] | footer["emails"]
    phones = jsonld["phones"] | footer["phones"]
    linkedin_urls = set(footer["linkedin_urls"])

    if not emails and not phones and not linkedin_urls:
        whole_page = _scan_zone_for_contacts(soup, page_url)
        emails = whole_page["emails"]
        phones = whole_page["phones"]
        linkedin_urls = whole_page["linkedin_urls"]
    elif not emails:
        # A footer with only a phone number is common; an email (a mailto link
        # or the contact section) is often elsewhere on the page. Emails are
        # specific enough that a whole-page scan rarely misfires.
        emails = find_emails(soup)

    title = soup.title.string.strip() if soup.title and soup.title.string else ""

    name_hints = []
    for tag in soup.find_all(["h1", "h2", "h3"]):
        t = tag.get_text(strip=True)
        if t and len(t.split()) <= 6:
            name_hints.append(t)

    follow_links = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        label = a.get_text(strip=True).lower()
        if any(k in href.lower() or k in label for k in ("contact", "about", "team", "reach", "location")):
            follow_links.append(urljoin(page_url, href))

    return {
        "title": title,
        "emails": emails,
        "phones": phones,
        "linkedin_urls": linkedin_urls,
        "name_hints": name_hints[:10],
        "follow_links": list(dict.fromkeys(follow_links))[:5],
    }
