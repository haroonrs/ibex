import unittest
from unittest import mock

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.orchestration import enrichment
from ibex_api.modules.lead_finder.schemas import CampaignTarget, Lead, LeadSource
from ibex_api.modules.lead_finder.tools.search_chain import ProviderUnavailable, SearchChain
from ibex_api.modules.lead_finder.tools.yellow_pages import parse_results
from ibex_api.modules.lead_finder.usage import RunUsage, track_usage

CAMPAIGN = CampaignTarget(campaign_id="c-1", state="California", cities_or_areas=["Irvine"], industries=["Dentists"])


def hit(link):
    return {"title": "t", "link": link, "snippet": "s"}


class SearchChainTests(unittest.TestCase):
    def setUp(self):
        settings = get_settings()
        self.patch = mock.patch.multiple(
            settings, SEARCH_PROVIDERS=["searxng", "ddgs", "tavily"], SEARCH_PROVIDER_COOLDOWN_SECONDS=60
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_falls_back_and_skips_a_failed_provider_for_a_while(self):
        calls = []

        def broken(query, n, page):
            calls.append("searxng")
            raise RuntimeError("429 Too Many Requests")

        def ddgs(query, n, page):
            calls.append("ddgs")
            return [hit("https://a.com")]

        chain = SearchChain({"searxng": broken, "ddgs": ddgs})
        usage = RunUsage()
        with track_usage(usage):
            self.assertEqual(chain.search("q1")[0], [hit("https://a.com")])
            self.assertEqual(chain.search("q2")[0], [hit("https://a.com")])
        # searxng is cooling down after its failure, so q2 went straight to ddgs.
        self.assertEqual(calls, ["searxng", "ddgs", "ddgs"])
        self.assertEqual(usage.calls["free_searches"], 2)

    def test_empty_results_try_the_next_engine_and_unconfigured_ones_are_skipped(self):
        def tavily(query, n, page):
            raise ProviderUnavailable("no key")

        chain = SearchChain({
            "searxng": lambda q, n, p: [],
            "ddgs": lambda q, n, p: [hit("https://b.com"), {"title": "x", "link": "javascript:void(0)", "snippet": ""}],
            "tavily": tavily,
        })
        self.assertEqual(chain.search("q"), ([hit("https://b.com")], None))

    def test_reports_an_error_only_when_every_provider_failed(self):
        def broken(query, n, page):
            raise RuntimeError("blocked")

        chain = SearchChain({"searxng": broken, "ddgs": lambda q, n, p: []})
        results, error = chain.search("q")
        self.assertEqual(results, [])
        self.assertIn("searxng: blocked", error)
        # All providers answered "no results": that's not an error.
        self.assertEqual(SearchChain({"searxng": lambda q, n, p: []}).search("q"), ([], None))

    def test_results_are_cached(self):
        provider = mock.Mock(return_value=[hit("https://c.com")])
        chain = SearchChain({"searxng": provider})
        chain.search("same")
        chain.search("same")
        provider.assert_called_once()


YELLOW_PAGES_HTML = """
<div class="search-results organic">
  <div class="result" data-ypid="1">
    <a class="business-name" href="/irvine-ca/mip/alpha-dental-1"><span>Alpha Dental</span></a>
    <div class="categories"><a href="/irvine-ca/dentists">Dentists</a><a href="#">Cosmetic Dentistry</a></div>
    <a class="track-visit-website" href="https://alphadental.com">Website</a>
    <div class="phones phone primary">(949) 555-0100</div>
    <div class="adr"><div class="street-address">1 Main St</div><div class="locality">Irvine, CA 92618</div></div>
  </div>
  <div class="result" data-ypid="2">
    <a class="business-name" href="/irvine-ca/mip/beta-2"><span>Beta Smiles</span></a>
    <div class="phones phone primary">(949) 555-0101</div>
  </div>
</div>
"""


class YellowPagesTests(unittest.TestCase):
    def test_parses_business_cards(self):
        alpha, beta = parse_results(YELLOW_PAGES_HTML)
        self.assertEqual(alpha["name"], "Alpha Dental")
        self.assertEqual(alpha["phone"], "(949) 555-0100")
        self.assertEqual(alpha["website"], "https://alphadental.com")
        self.assertEqual(alpha["listing_url"], "https://www.yellowpages.com/irvine-ca/mip/alpha-dental-1")
        self.assertEqual(alpha["address"], "1 Main St, Irvine, CA 92618")
        self.assertEqual(alpha["categories"], ["Dentists", "Cosmetic Dentistry"])
        self.assertIsNone(beta["website"])
        self.assertIsNone(beta["address"])


def evidence(**overrides):
    item = {
        "source": {
            "source_name": "Alpha Dental",
            "url": "https://alphadental.com",
            "category": "Dentists",
            "city": "Irvine",
            "public_phone": "(949) 555-0100",
            "evidence_urls": ["https://www.yellowpages.com/irvine-ca/mip/alpha-dental-1"],
        },
        "website": "https://alphadental.com",
        "pages": [
            {"url": "https://www.yellowpages.com/irvine-ca/mip/alpha-dental-1", "emails": ["ads@yellowpages.com"]},
            {"url": "https://alphadental.com/contact", "emails": ["jane@alphadental.com", "info@alphadental.com"],
             "linkedin_urls": ["https://www.linkedin.com/company/alpha-dental"]},
        ],
        "search_results": [],
    }
    item.update(overrides)
    return item


class RulesExtractionTests(unittest.TestCase):
    def test_builds_a_lead_from_the_business_own_pages(self):
        lead = enrichment.rules_lead(evidence(), CAMPAIGN)
        self.assertEqual(lead.name, "Alpha Dental")
        self.assertEqual(lead.phone, "(949) 555-0100")
        # The general mailbox at the business's domain, never the directory's.
        self.assertEqual(lead.business_email, "info@alphadental.com")
        self.assertEqual(lead.company_linkedin_url, "https://www.linkedin.com/company/alpha-dental")
        self.assertIn("https://alphadental.com/contact", lead.source_urls)

    def test_directory_email_and_exclusions(self):
        item = evidence(website=None, pages=[])
        item["source"]["public_email"] = "hello@alpha.com"
        self.assertEqual(enrichment.rules_lead(item, CAMPAIGN).business_email, "hello@alpha.com")
        excluded = CAMPAIGN.model_copy(update={"exclusion_keywords": ["alpha"]})
        self.assertIsNone(enrichment.rules_lead(evidence(), excluded))

    def test_a_found_website_must_belong_to_the_business(self):
        name = "Martinez Servicios De Impuestos"
        self.assertFalse(enrichment.is_business_site({"link": "https://www.moodys.com/x", "title": "Moody's"}, name))
        self.assertTrue(enrichment.is_business_site({"link": "https://martinez-impuestos.com", "title": "Inicio"}, name))
        self.assertTrue(enrichment.is_business_site(
            {"link": "https://www.taxrpo.com", "title": "Patricia Ann Mcalexander PC | Houston CPA"}, "Patricia Ann Mcalexander PC"))

    def test_ai_output_is_grounded_in_the_evidence(self):
        item = evidence()
        item["pages"].append({"url": "https://alphadental.com/team", "people_text": "Dr. Jane Doe, DDS founded Alpha Dental."})
        leads = [
            Lead(name="Alpha Dental", phone="949.555.0100", business_email="info@alphadental.com",
                 decision_maker_name="Dr. Jane Doe, DDS", decision_maker_role="Owner"),
            # Contacts from a snippet about someone else, a person read into a brand name.
            Lead(name="Teddy Bear Dental", phone="(949) 555-9999", business_email="prof@uci.edu",
                 decision_maker_name="Dr. Teddy", decision_maker_role="Owner"),
            Lead(name="JB Handyman", decision_maker_name="JB Handyman", decision_maker_role="Owner"),
        ]
        enrichment.ground_leads(leads, [item])
        kept, dropped, business_as_person = leads
        self.assertIsNone(business_as_person.decision_maker_name)
        self.assertEqual((kept.phone, kept.business_email, kept.decision_maker_name),
                         ("949.555.0100", "info@alphadental.com", "Dr. Jane Doe, DDS"))
        self.assertEqual((dropped.phone, dropped.business_email, dropped.decision_maker_name, dropped.decision_maker_role),
                         (None, None, None, None))

    @mock.patch.object(enrichment, "build_lead_extractor_agent")
    @mock.patch.object(enrichment, "gather_evidence", side_effect=lambda s, c, f, e: evidence())
    def test_ai_failure_falls_back_to_rules(self, _gather, build_agent):
        build_agent.return_value.run.side_effect = RuntimeError("429 rate limit")
        sources = [LeadSource(source_name="Alpha Dental", url="https://alphadental.com", why_relevant="t")]
        leads = enrichment.enrich_sources(sources, 5, CAMPAIGN)
        self.assertEqual([lead.business_email for lead in leads], ["info@alphadental.com"])

    @mock.patch.object(enrichment, "build_lead_extractor_agent")
    @mock.patch.object(enrichment, "gather_evidence", side_effect=lambda s, c, f, e: evidence())
    def test_rules_mode_uses_no_model(self, _gather, build_agent):
        sources = [LeadSource(source_name="Alpha Dental", url="https://alphadental.com", why_relevant="t")]
        with mock.patch.object(get_settings(), "LEAD_EXTRACTION_MODE", "rules"):
            leads = enrichment.enrich_sources(sources, 5, CAMPAIGN)
        self.assertEqual(len(leads), 1)
        build_agent.assert_not_called()


if __name__ == "__main__":
    unittest.main()
