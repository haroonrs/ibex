"""V2 enrichment: collect each business's contact evidence with plain code (in
parallel), then turn a whole batch into leads with ONE model call.

The V1 Lead Puller agent visits pages through tool calls, one model round trip
per page, re-sending the growing conversation each time; a 10-business batch
cost hundreds of thousands of tokens and minutes of rate-limit waits. Here the
same tools run directly, so the model only reads the collected evidence once.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import re
from typing import Any, Callable, List, Optional
from urllib.parse import urlparse

from ibex_api.modules.lead_finder.agents import build_lead_extractor_agent
from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.schemas import CampaignTarget, Lead, LeadList, LeadSource
from ibex_api.modules.lead_finder.tools import discover_contact_pages, scrape_contacts
from ibex_api.modules.lead_finder.tools.contact_extraction import EMAIL_RE, clean_email, is_linkedin_url
from ibex_api.modules.lead_finder.tools.people_pages import people_page
from ibex_api.modules.lead_finder.tools.search_chain import search as web_search_results
from ibex_api.modules.lead_finder.usage import current_usage, submit_in_context

logger = logging.getLogger(__name__)

# Listing/social sites: a page there is not the business's own website.
NOT_OWN_SITE = (
    "google.com", "yellowpages.com", "sulekha.com", "yelp.com", "facebook.com", "instagram.com",
    "linkedin.com", "twitter.com", "x.com", "bbb.org", "mapquest.com", "angi.com", "nextdoor.com",
    "tripadvisor.com", "chamberofcommerce.com", "manta.com", "zoominfo.com", "bizapedia.com",
    # Pages Yellow Pages hosts for listed businesses, and OpenStreetMap.
    "localsearch.com", "placeweb.site", "yp.com", "openstreetmap.org",
)
# What the model sometimes writes when it has no person to name.
PLACEHOLDER_NAMES = {"unknown", "n/a", "na", "none", "null", "not available", "not found", "owner", "manager"}
MAX_CONTACT_PAGES = 2
# Mailbox names of a business's general address (vs. a named person's).
GENERIC_MAILBOXES = (
    "info", "contact", "office", "hello", "admin", "sales", "support", "enquiries", "inquiries", "booking",
    "bookings", "reservations", "frontdesk", "front.desk", "team", "mail", "help", "service", "appointments",
)
# Returns True once the person has stopped the run.
StopCheck = Callable[[], bool]


def _host(url: Optional[str]) -> str:
    return urlparse(url or "").netloc.lower().removeprefix("www.")


def _is_own_site(url: Optional[str]) -> bool:
    host = _host(url)
    return bool(host) and not any(host == d or host.endswith(f".{d}") for d in NOT_OWN_SITE)


def _is_google(url: Optional[str]) -> bool:
    host = _host(url)
    return host == "google.com" or host.endswith(".google.com")


def search_name(name: str) -> str:
    """Business name for a quoted search: directory titles often append the
    address or a tagline ("Eric Kim, DDS - Blair G Ota Inc, 4980 Barranca...")."""
    short = re.split(r"\s[|\-–—]\s|,|\.\.\.|…", name)[0].strip()
    return short if len(short) >= 3 else name.strip()


def valid_phone(phone: Optional[str], country: Optional[str]) -> Optional[str]:
    """Drop numbers that can't be North American phone numbers on US/Canada
    campaigns (page scans sometimes pick up IDs or other digit runs)."""
    if not phone or (country or "United States") not in ("United States", "Canada"):
        return phone
    digits = re.sub(r"\D", "", phone)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return phone if len(digits) == 10 and digits[0] in "23456789" and digits[3] in "23456789" else None


# Words too common in business names to tie a website to one business.
GENERIC_NAME_WORDS = {
    "the", "and", "inc", "llc", "ltd", "corp", "company", "group", "services", "service", "solutions", "center",
    "centre", "studio", "shop", "store", "restaurant", "cafe", "salon", "dental", "dentistry", "clinic", "medical",
    "law", "office", "offices", "tax", "accounting", "cpa", "dds", "md", "pc", "pllc", "de", "del", "la",
}
# Words that show a "person" is really a business name ("JB Handyman").
BUSINESS_WORDS = {
    "inc", "llc", "ltd", "corp", "company", "group", "services", "service", "solutions", "studio", "shop", "store",
    "restaurant", "cafe", "salon", "dental", "dentistry", "clinic", "medical", "law", "office", "tax", "accounting",
    "handyman", "plumbing", "plumber", "rooter", "electric", "electrical", "repair", "construction", "cleaning",
    "roofing", "hvac", "auto", "kitchen", "grill", "spa", "beauty", "barbershop", "nails", "pizza", "bakery",
    "insurance", "realty", "properties", "pharmacy", "landscaping", "painting",
}


def is_business_site(result: dict[str, Any], name: str) -> bool:
    """A search result found for a business is its own website only if the
    domain carries a distinctive word of its name ("jccpas.com" for "JC CPAs
    and Advisors") or the page title starts with the name. Otherwise the first
    hit is often a different company that merely shares a word."""
    words = [w for w in re.findall(r"[a-z0-9]{3,}", name.lower()) if w not in GENERIC_NAME_WORDS]
    host = _host(result.get("link")).replace("-", "")
    if any(word in host for word in words):
        return True
    # Initials, e.g. "kmandl.com" for "Kennemer-Masters & Lunsford".
    initials = "".join(w[0] for w in re.findall(r"[a-z]+", name.lower()) if w not in GENERIC_NAME_WORDS)
    if len(initials) >= 2 and host.startswith(initials):
        return True
    title = re.sub(r"[^a-z0-9 ]", "", (result.get("title") or "").lower())
    short = re.sub(r"[^a-z0-9 ]", "", name.lower()).strip()
    return bool(short) and title.startswith(short)


def _has_email(page: dict[str, Any]) -> bool:
    return bool(page.get("emails"))


def emails_at_domain(results: list[dict[str, Any]], domain: str) -> list[str]:
    """Emails at the business's own domain quoted in search result snippets."""
    found = []
    for result in results:
        for match in EMAIL_RE.findall(f"{result.get('title') or ''} {result.get('snippet') or ''}"):
            email = clean_email(match)
            if email and (email.endswith(f"@{domain}") or email.endswith(f".{domain}")):
                found.append(email)
    return list(dict.fromkeys(found))


def _scrape(url: str) -> dict[str, Any]:
    try:
        return json.loads(scrape_contacts(url))
    except Exception as exc:  # a bad page must not sink the batch
        return {"url": url, "error": str(exc)}


def _search(query: str, num_results: int) -> list[dict[str, Any]]:
    try:
        results, _ = web_search_results(query, num_results)
    except Exception:
        return []
    return [{**r, "snippet": r["snippet"][:200]} for r in results]


def _people_page(website: str) -> Optional[dict[str, Any]]:
    try:
        return people_page(website)
    except Exception:  # a bad page must not sink the batch
        return None


def gather_evidence(
    source: LeadSource,
    campaign: CampaignTarget,
    find_decision_makers: bool,
    search_for_emails: bool = True,
) -> dict[str, Any]:
    """Scraped contact pages and search results for one business."""
    location = source.city or campaign.location_label()
    name = search_name(source.source_name)
    searches: list[dict[str, Any]] = []
    website = source.url if _is_own_site(source.url) else None

    # Directory listings and Maps-only results: look up the business's own site.
    if not website:
        results = _search(f'"{name}" {location}', 5)
        searches.extend(results)
        website = next((r["link"] for r in results if _is_own_site(r.get("link")) and is_business_site(r, name)), None)

    pages: list[dict[str, Any]] = []
    if source.url and not _is_own_site(source.url) and not _is_google(source.url):
        pages.append(_scrape(source.url))  # the directory listing itself often has a phone
    if website:
        home = _scrape(website)  # also follows the site's Contact/About links for an email
        pages.append(home)
        if not _has_email(home):
            # Contact pages the home page doesn't link to, from the sitemap.
            try:
                candidates = json.loads(discover_contact_pages(website)).get("candidate_urls", [])
            except Exception:
                candidates = []
            for url in candidates[:MAX_CONTACT_PAGES]:
                page = _scrape(url)
                pages.append(page)
                if _has_email(page):
                    break
        domain = _host(website)
        if search_for_emails and domain and not any(_has_email(page) for page in pages):
            # An email published elsewhere (directories, social profiles, PDFs).
            found = emails_at_domain(_search(f'"@{domain}"', 5), domain)
            if found:
                pages.append({"url": f"web search for @{domain}", "emails": found})

    if find_decision_makers:
        # Individuals behind the business: its own team/about page, then the
        # web and LinkedIn (result titles read "Jane Doe - Owner - Acme").
        if website:
            people = _people_page(website)
            if people:
                pages.append(people)
        roles = " OR ".join(f'"{role}"' for role in (campaign.decision_maker_roles or ["Owner", "Founder"])[:3])
        searches.extend(_search(f'"{name}" {location} ({roles})', 5))
        searches.extend(
            r for r in _search(f'site:linkedin.com/in "{name}" {location}', 5) if is_linkedin_url(r.get("link", ""))
        )

    return {
        "source": source.model_dump(
            include={
                "source_name", "url", "category", "business_address", "city", "public_phone", "public_email",
                "google_place_id",
                "google_maps_url", "rating", "review_count", "business_status", "business_types", "source_type",
                "evidence_urls", "found_by",
            },
            exclude_none=True,
        ),
        "website": website,
        "pages": [
            {k: v for k, v in page.items() if v not in (None, [], "")}
            for page in pages
        ],
        "search_results": searches,
    }


def clean_lead_contacts(lead: Lead, country: Optional[str]) -> None:
    """Drop contact values the model put in the wrong field: a digit run that
    isn't a phone, an invalid email, an Instagram/Facebook link as LinkedIn,
    or a placeholder such as "Unknown" as the decision maker."""
    lead.phone = valid_phone(lead.phone, country)
    lead.business_email = clean_email(lead.business_email) if lead.business_email else None
    lead.personal_email = clean_email(lead.personal_email) if lead.personal_email else None
    for field in ("linkedin_url", "company_linkedin_url"):
        url = getattr(lead, field)
        if url and not is_linkedin_url(url):
            setattr(lead, field, None)
    if (lead.decision_maker_name or "").strip().lower() in PLACEHOLDER_NAMES:
        lead.decision_maker_name = None
        lead.decision_maker_role = None


def _domain_of(email: str) -> str:
    return email.rsplit("@", 1)[-1]


def _found_by(source: dict[str, Any]) -> list[str]:
    """The sources that listed a business, from its evidence record."""
    return list(source.get("found_by") or ([source["source_type"]] if source.get("source_type") else []))


def rules_lead(item: dict[str, Any], campaign: CampaignTarget) -> Optional[Lead]:
    """A lead built from one business's evidence without a model: the
    directory's phone/email plus what the business's own pages show. It
    can't judge the specialty or name decision makers, which the AI mode does."""
    source = item["source"]
    name = (source.get("source_name") or "").strip()
    if not name or any(k.lower() in name.lower() for k in campaign.exclusion_keywords if k.strip()):
        return None
    website = item.get("website")
    own_host = _host(website)
    own_pages = [
        page for page in item["pages"]
        if (own_host and _host(page.get("url")) == own_host) or str(page.get("url", "")).startswith("web search for @")
    ]
    emails = [e for page in own_pages for e in page.get("emails", [])]
    if source.get("public_email"):
        emails.append(source["public_email"])
    emails = list(dict.fromkeys(e for e in map(clean_email, emails) if e))
    at_domain = [e for e in emails if own_host and (_domain_of(e) == own_host or _domain_of(e).endswith(f".{own_host}"))]
    preferred = at_domain or emails
    business_email = next((e for e in preferred if e.split("@")[0] in GENERIC_MAILBOXES), preferred[0] if preferred else None)
    phones = [source.get("public_phone"), *(p for page in own_pages for p in page.get("phones", []))]
    phone = next((p for p in phones if valid_phone(p, campaign.country)), None)
    linkedin = [u for page in own_pages for u in page.get("linkedin_urls", []) if is_linkedin_url(u)]
    page_urls = [page["url"] for page in item["pages"] if str(page.get("url", "")).startswith("http")]
    return Lead(
        name=name,
        business_name=name,
        category=source.get("category"),
        website=website,
        address=source.get("business_address"),
        city=source.get("city"),
        phone=phone,
        business_email=business_email,
        company_linkedin_url=next((u for u in linkedin if "/company/" in u), None),
        source_url=website or source.get("url"),
        source_urls=list(dict.fromkeys([*source.get("evidence_urls", []), *page_urls])),
        google_place_id=source.get("google_place_id"),
        google_maps_url=source.get("google_maps_url"),
        rating=source.get("rating"),
        review_count=source.get("review_count"),
        business_status=source.get("business_status"),
        found_by=_found_by(source),
    )


def _digits(phone: Optional[str]) -> str:
    return re.sub(r"\D", "", phone or "")[-10:]


# Honorifics and credentials around a person's name ("Dr. Jane Doe, DDS").
NAME_NOISE = re.compile(r"\b(?:dr|mr|mrs|ms|prof|dds|dmd|md|do|phd|cpa|esq|jr|sr|rn|np|pa)\b\.?", re.IGNORECASE)


def ground_leads(leads: List[Lead], evidence: list[dict[str, Any]]) -> None:
    """Remove what the model wrote that the collected evidence doesn't show:
    an email or phone no scraped page (or the directory) listed, or a decision
    maker without a full name found in the evidence. Search snippets about a
    namesake elsewhere and names read into a brand ("Teddy Bear Dental" ->
    "Dr. Teddy") are the usual sources of such errors."""
    emails: set[str] = set()
    phones: set[str] = set()
    for item in evidence:
        source = item.get("source", {})
        emails.update(e.lower() for e in [source.get("public_email")] if e)
        phones.add(_digits(source.get("public_phone")))
        for page in item.get("pages", []):
            emails.update(e.lower() for e in page.get("emails", []))
            phones.update(_digits(p) for p in page.get("phones", []))
    phones.discard("")
    text = json.dumps(evidence).lower()
    for lead in leads:
        if lead.business_email and lead.business_email.lower() not in emails:
            lead.business_email = None
        if lead.personal_email and lead.personal_email.lower() not in emails:
            lead.personal_email = None
        if lead.phone and _digits(lead.phone) not in phones:
            lead.phone = None
        if lead.decision_maker_name:
            words = re.findall(r"[a-z][a-z'-]+", NAME_NOISE.sub(" ", lead.decision_maker_name.lower()))
            names_a_business = any(word in BUSINESS_WORDS for word in words)
            if len(words) < 2 or names_a_business or not all(word in text for word in (words[0], words[-1])):
                lead.decision_maker_name = None
                lead.decision_maker_role = None
                lead.linkedin_url = None


def _name_key(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def attach_found_by(leads: List[Lead], evidence: list[dict[str, Any]]) -> None:
    """Set each lead's ``found_by`` from the source it came from, found by Google
    place ID, then website, then business name. Always overwritten, because a
    model's own answer for this field can't be trusted."""
    by_place: dict[str, list[str]] = {}
    by_host: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}
    for item in evidence:
        source = item.get("source", {})
        found_by = _found_by(source)
        if source.get("google_place_id"):
            by_place[source["google_place_id"]] = found_by
        for url in (item.get("website"), source.get("url")):
            if _is_own_site(url):
                by_host.setdefault(_host(url), found_by)
        by_name.setdefault(_name_key(source.get("source_name")), found_by)
    for lead in leads:
        found = (
            by_place.get(lead.google_place_id or "")
            or by_host.get(_host(lead.website) if _is_own_site(lead.website) else "")
            or by_name.get(_name_key(lead.business_name or lead.name))
        )
        lead.found_by = list(found or [])


def finalize_leads(raw_leads: List[Lead], lead_count: int, campaign: CampaignTarget) -> List[Lead]:
    """Keep qualified leads (a phone or an email), score/deduplicate them and
    stamp the campaign."""
    from ibex_api.modules.lead_finder.lead_quality import is_qualified, score_and_deduplicate_leads

    for lead in raw_leads:
        clean_lead_contacts(lead, lead.country or campaign.country)
    valid = [lead for lead in raw_leads if is_qualified(lead)]
    leads = score_and_deduplicate_leads(valid)[:lead_count]
    for lead in leads:
        lead.campaign_id = campaign.campaign_id
        lead.campaign_name = campaign.campaign_name
        lead.state = lead.state or campaign.state
        lead.country = lead.country or campaign.country
    return leads


def enrich_sources(
    sources: List[LeadSource],
    lead_count: int,
    campaign: CampaignTarget,
    find_decision_makers: bool = True,
    on_source_done: Optional[Callable[[], None]] = None,
    search_for_emails: bool = True,
    should_stop: Optional[StopCheck] = None,
) -> List[Lead]:
    """Evidence for every source in parallel, then one extraction call.
    Once ``should_stop()`` is true, the remaining businesses aren't researched
    and the extraction call (the AI cost) is skipped."""
    stopped = should_stop or (lambda: False)
    workers = max(1, min(get_settings().ENRICHMENT_FETCH_CONCURRENCY, len(sources) or 1))

    def gather(source: LeadSource) -> Optional[dict[str, Any]]:
        if stopped():
            return None
        try:
            return gather_evidence(source, campaign, find_decision_makers, search_for_emails)
        finally:
            if on_source_done:
                on_source_done()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        evidence = [f.result() for f in [submit_in_context(pool, gather, s) for s in sources]]
    evidence = [item for item in evidence if item]
    if stopped() or not evidence:
        return []

    if get_settings().LEAD_EXTRACTION_MODE == "rules":
        raw_leads = [lead for lead in (rules_lead(item, campaign) for item in evidence) if lead]
    else:
        try:
            raw_leads = _extract_with_ai(evidence, lead_count, campaign)
            ground_leads(raw_leads, evidence)
        except Exception:
            # Rate limit, outage or malformed output: the scraped contacts
            # are still good, so build the leads without the model.
            logger.exception("[Enrichment] AI extraction failed; building leads with rules")
            raw_leads = [lead for lead in (rules_lead(item, campaign) for item in evidence) if lead]
    attach_found_by(raw_leads, evidence)
    leads = finalize_leads(raw_leads, lead_count, campaign)
    logger.info("[Enrichment] %d leads from %d sources", len(leads), len(sources))
    return leads


def _extract_with_ai(evidence: list[dict[str, Any]], lead_count: int, campaign: CampaignTarget) -> List[Lead]:
    agent = build_lead_extractor_agent(lead_count)
    agent_input = (
        f"Campaign target:\n{campaign.model_dump_json(exclude_none=True)}\n\n"
        f"Businesses and their collected evidence:\n{json.dumps(evidence, separators=(',', ':'))}\n\n"
        f"Return at most {lead_count} leads."
    )
    run_output = agent.run(input=agent_input)
    usage = current_usage()
    if usage is not None:
        usage.add_tokens(getattr(agent.model, "id", None), run_output.metrics)
    result = run_output.content
    if not isinstance(result, LeadList):
        raise RuntimeError(f"Lead extraction returned no structured result: {str(result)[:200]}")
    return result.leads
