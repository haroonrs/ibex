import json
from urllib.parse import urlparse

from ibex_api.modules.lead_finder.tools.contact_extraction import extract_contacts
from ibex_api.modules.lead_finder.tools.scraping import fetch_with_fallback

MAX_FOLLOW_LINKS = 3


def scrape_contacts(url: str) -> str:
    """
    Scrape a webpage for lead contact details: emails and phone numbers from
    schema.org JSON-LD structured data, the page footer (mailto:/tel: links and
    text), and - only if those find nothing - a broader scan of the whole page
    (mailto:/tel: links and page text) plus LinkedIn URLs. If still nothing useful
    is found, follows same-site About/Contact/Team links one level deep
    until an email is found.

    Uses a multi-engine fallback chain (requests -> Scrapling -> Crawl4AI ->
    Playwright) so JavaScript-rendered pages still work, bounded by
    SCRAPER_MAX_ATTEMPTS.

    Args:
        url (str): The URL of the small business webpage to scrape.

    Returns:
        str: JSON string with keys: url, page_title, emails, phones, linkedin_urls,
             candidate_name_hints (short heading text near contact info, may indicate a
             person's or business's name).
    """
    result = fetch_with_fallback(url)
    if not result.success or not result.html:
        return json.dumps({"url": url, "error": f"Could not fetch page: {result.error}"})

    data = extract_contacts(result.html, url)

    # Follow same-site Contact/About/Team links until an email turns up: a
    # home page often shows only a phone number, with the email on Contact.
    if not data["emails"]:
        for link in data["follow_links"][:MAX_FOLLOW_LINKS]:
            if urlparse(link).netloc != urlparse(url).netloc or link.rstrip("/") == url.rstrip("/"):
                continue
            sub_result = fetch_with_fallback(link)
            if not sub_result.success or not sub_result.html:
                continue
            sub_data = extract_contacts(sub_result.html, link)
            data["emails"] |= sub_data["emails"]
            data["phones"] |= sub_data["phones"]
            data["linkedin_urls"] |= sub_data["linkedin_urls"]
            data["name_hints"].extend(sub_data["name_hints"])
            if data["emails"]:
                break

    return json.dumps(
        {
            "url": url,
            "page_title": data["title"],
            "emails": sorted(data["emails"]),
            "phones": sorted(data["phones"]),
            "linkedin_urls": sorted(data["linkedin_urls"]),
            "candidate_name_hints": data["name_hints"][:10],
        }
    )
