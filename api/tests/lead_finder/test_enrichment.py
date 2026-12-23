import json
import unittest
from types import SimpleNamespace
from unittest import mock

from ibex_api.modules.lead_finder.orchestration import enrichment
from ibex_api.modules.lead_finder.schemas import CampaignTarget, Lead, LeadList, LeadSource
from ibex_api.modules.lead_finder.usage import RunUsage, track_usage

CAMPAIGN = CampaignTarget(campaign_id="c-1", state="California", cities_or_areas=["Irvine"],
                          industries=["Dentists"], decision_maker_roles=["Owner"])


def results(*items):
    return [{"title": "", "snippet": "", **item} for item in items]


def scraped(url, emails=(), phones=()):
    return json.dumps({"url": url, "emails": list(emails), "phones": list(phones), "linkedin_urls": []})


class GatherEvidenceTests(unittest.TestCase):
    @mock.patch.object(enrichment, "people_page", return_value={"url": "https://alphadental.com/team", "people_text": "Dr. Jane Doe, owner"})
    @mock.patch.object(enrichment, "discover_contact_pages")
    @mock.patch.object(enrichment, "web_search_results")
    @mock.patch.object(enrichment, "scrape_contacts")
    def test_directory_listing_finds_the_business_site(self, scrape, search, discover, _people):
        search.side_effect = [
            (results({"link": "https://www.yelp.com/biz/alpha"}, {"link": "https://alphadental.com/"}), None),
            (results({"link": "https://example.org/news", "snippet": "Jane Doe, Owner at Alpha Dental"}), None),
            (results({"link": "https://www.linkedin.com/in/jane", "title": "Jane Doe - Owner - Alpha Dental"},
                     {"link": "https://example.org/not-linkedin"}), None),
        ]
        scrape.side_effect = lambda url: scraped(url, emails=["hi@alphadental.com"]) if "alphadental" in url else scraped(url, phones=["949-555-0100"])
        source = LeadSource(source_name="Alpha Dental", url="https://www.yellowpages.com/irvine/alpha", why_relevant="t",
                            source_type="yellow_pages", city="Irvine")

        evidence = enrichment.gather_evidence(source, CAMPAIGN, find_decision_makers=True)

        self.assertEqual(evidence["website"], "https://alphadental.com/")
        self.assertEqual([p["url"] for p in evidence["pages"]],
                         ["https://www.yellowpages.com/irvine/alpha", "https://alphadental.com/", "https://alphadental.com/team"])
        # Site lookup (2) + decision-maker search (1) + LinkedIn profiles only (1).
        self.assertEqual(len(evidence["search_results"]), 4)
        self.assertIn('"Owner"', search.call_args_list[1].args[0])
        self.assertTrue(search.call_args_list[2].args[0].startswith("site:linkedin.com/in"))
        discover.assert_not_called()  # the home page already had contacts

    @mock.patch.object(enrichment, "discover_contact_pages")
    @mock.patch.object(enrichment, "web_search_results")
    @mock.patch.object(enrichment, "scrape_contacts")
    def test_own_site_without_email_keeps_looking_past_a_phone(self, scrape, search, discover):
        discover.return_value = json.dumps({"candidate_urls": ["https://beta.com/about", "https://beta.com/contact"]})
        scrape.side_effect = lambda url: scraped(url, phones=["555-0101"]) if url.endswith("/about") else scraped(url)
        source = LeadSource(source_name="Beta", url="https://beta.com", why_relevant="t", city="Irvine")

        evidence = enrichment.gather_evidence(source, CAMPAIGN, find_decision_makers=False, search_for_emails=False)

        self.assertEqual([p["url"] for p in evidence["pages"]],
                         ["https://beta.com", "https://beta.com/about", "https://beta.com/contact"])
        search.assert_not_called()

    @mock.patch.object(enrichment, "discover_contact_pages", return_value=json.dumps({"candidate_urls": []}))
    @mock.patch.object(enrichment, "web_search_results")
    @mock.patch.object(enrichment, "scrape_contacts")
    def test_no_email_on_site_searches_for_its_domain(self, scrape, search, _discover):
        scrape.side_effect = lambda url: scraped(url, phones=["555-0101"])
        search.return_value = (results(
            {"link": "https://x.com", "snippet": "Contact us at Info@Beta.com or someone@other.com"},
        ), None)
        source = LeadSource(source_name="Beta", url="https://beta.com", why_relevant="t", city="Irvine")

        evidence = enrichment.gather_evidence(source, CAMPAIGN, find_decision_makers=False)

        self.assertEqual(search.call_args.args[0], '"@beta.com"')
        self.assertEqual(evidence["pages"][-1], {"url": "web search for @beta.com", "emails": ["info@beta.com"]})


class EnrichSourcesTests(unittest.TestCase):
    @mock.patch.object(enrichment, "build_lead_extractor_agent")
    @mock.patch.object(enrichment, "gather_evidence",
                       side_effect=lambda s, c, f, e: {"source": {"source_name": s.source_name, "public_phone": "(949) 555-0100"}})
    def test_one_model_call_per_batch_with_usage(self, _gather, build_agent):
        agent = build_agent.return_value
        agent.model = SimpleNamespace(id="gpt-4o-mini")
        agent.run.return_value = SimpleNamespace(
            content=LeadList(leads=[Lead(name="A", phone="949-555-0100"), Lead(name="No contact")]),
            metrics=SimpleNamespace(input_tokens=3000, output_tokens=500, cache_read_tokens=0),
        )
        sources = [LeadSource(source_name=f"S{i}", url=f"https://s{i}.com", why_relevant="t") for i in range(3)]
        done = []
        usage = RunUsage()

        with track_usage(usage):
            leads = enrichment.enrich_sources(sources, 3, CAMPAIGN, on_source_done=lambda: done.append(1))

        agent.run.assert_called_once()
        self.assertEqual([lead.name for lead in leads], ["A"])
        self.assertEqual(leads[0].campaign_id, "c-1")
        self.assertEqual(len(done), 3)
        self.assertEqual(usage.snapshot()["total_tokens"], 3500)


    @mock.patch.object(enrichment, "build_lead_extractor_agent")
    @mock.patch.object(enrichment, "gather_evidence")
    def test_stopped_run_skips_research_and_the_model_call(self, gather, build_agent):
        sources = [LeadSource(source_name="S", url="https://s.com", why_relevant="t")]

        leads = enrichment.enrich_sources(sources, 3, CAMPAIGN, should_stop=lambda: True)

        self.assertEqual(leads, [])
        gather.assert_not_called()
        build_agent.return_value.run.assert_not_called()


class HelperTests(unittest.TestCase):
    def test_finalize_keeps_phone_or_email_leads_and_real_linkedin_urls(self):
        leads = enrichment.finalize_leads([
            Lead(name="Phone", phone="949-555-0100", company_linkedin_url="https://www.instagram.com/phone"),
            Lead(name="Email", business_email="hi@acme-dental.com", linkedin_url="https://www.linkedin.com/in/jane"),
            Lead(name="LinkedIn only", company_linkedin_url="https://www.linkedin.com/company/x"),
        ], 10, CAMPAIGN)

        by_name = {lead.name: lead for lead in leads}
        self.assertEqual(set(by_name), {"Phone", "Email"})
        self.assertIsNone(by_name["Phone"].company_linkedin_url)
        self.assertEqual(by_name["Email"].linkedin_url, "https://www.linkedin.com/in/jane")

    def test_search_name_drops_address_and_taglines(self):
        self.assertEqual(enrichment.search_name("Eric Kim, DDS - Blair G Ota Inc, 4980 Barranca Pkwy, #190, ..."), "Eric Kim")
        self.assertEqual(enrichment.search_name("Alpha Dental | Irvine Dentist"), "Alpha Dental")
        self.assertEqual(enrichment.search_name("Smith-Jones Dental"), "Smith-Jones Dental")

    def test_valid_phone_rejects_impossible_us_numbers(self):
        self.assertEqual(enrichment.valid_phone("+1 (949) 322-9778", "United States"), "+1 (949) 322-9778")
        self.assertIsNone(enrichment.valid_phone("1225646706", "United States"))
        self.assertIsNone(enrichment.valid_phone("12345", "United States"))
        self.assertEqual(enrichment.valid_phone("020 7946 0958", "United Kingdom"), "020 7946 0958")


if __name__ == "__main__":
    unittest.main()
