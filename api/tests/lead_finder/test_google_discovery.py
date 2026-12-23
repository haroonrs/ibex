import unittest
from unittest import mock

from ibex_api.modules.lead_finder.orchestration import discovery_v2, enrichment
from ibex_api.modules.lead_finder.orchestration.discovery_v2 import (
    Candidate, DiscoveryQuery, _google_places_fetch, _to_source, address_city, build_discovery_plan,
    discover_sources_v2, expand_google_cells, outside_area,
)
from ibex_api.modules.lead_finder.schemas import CampaignTarget, DiscoveryOptions, LeadSource
from ibex_api.modules.lead_finder.tools import openstreetmap
from ibex_api.modules.lead_finder.tools.google_places import grid_cells

MCKINNEY = (33.12, -96.76, 33.27, -96.58)  # south, west, north, east (about 17 x 17 km)

BUSINESS = {
    "name": "Alpha Dental", "address": "100 Main St, McKinney, TX", "phone": "(972) 555-0100",
    "website": "https://alphadental.example/", "rating": 4.8, "review_count": 132,
    "place_id": "ChIJ-1", "maps_url": "https://maps.google.com/?cid=1",
    "business_status": "OPERATIONAL", "types": ["dentist"],
}


class GridCellTests(unittest.TestCase):
    def test_city_is_split_into_cells_that_cover_it_without_leaving_it(self):
        cells = grid_cells(MCKINNEY, cell_km=6.0, max_cells=25)

        self.assertEqual(len(cells), 9)  # about 17 km a side, 6 km cells -> 3 x 3
        south, west, north, east = MCKINNEY
        self.assertEqual(min(c[0] for c in cells), south)
        self.assertEqual(min(c[1] for c in cells), west)
        self.assertEqual(max(c[2] for c in cells), north)
        self.assertEqual(max(c[3] for c in cells), east)
        for c in cells:
            self.assertTrue(south <= c[0] < c[2] <= north and west <= c[1] < c[3] <= east)

    def test_neighbouring_cells_overlap_a_little(self):
        cells = sorted(grid_cells(MCKINNEY, cell_km=6.0, max_cells=25))
        self.assertLess(cells[1][0], cells[0][2])  # next row starts before the previous one ends

    def test_a_huge_area_never_exceeds_the_cell_cap(self):
        california = (32.5, -124.4, 42.0, -114.1)
        self.assertLessEqual(len(grid_cells(california, cell_km=6.0, max_cells=25)), 25)
        self.assertLessEqual(len(grid_cells(california, cell_km=6.0, max_cells=4)), 4)

    def test_a_tiny_area_is_one_cell(self):
        self.assertEqual(len(grid_cells((33.2, -96.6, 33.21, -96.59))), 1)


class PlanExpansionTests(unittest.TestCase):
    def plan(self):
        campaign = CampaignTarget(state="Texas", cities_or_areas=["McKinney"], industries=["Dentists"])
        return build_discovery_plan(campaign, DiscoveryOptions(providers=["yellow_pages", "google_places"]))

    def test_each_google_query_becomes_one_query_per_cell(self):
        cells = [(1.0, 2.0, 3.0, 4.0), (5.0, 6.0, 7.0, 8.0), (9.0, 10.0, 11.0, 12.0)]

        plan = expand_google_cells(self.plan(), cells_for=lambda query: cells)

        self.assertEqual([q.provider for q in plan], ["yellow_pages"] + ["google_places"] * 3)
        self.assertEqual([q.cell for q in plan if q.provider == "google_places"], cells)
        self.assertIsNone(plan[0].cell)

    def test_a_place_that_cannot_be_located_keeps_its_single_query(self):
        plan = expand_google_cells(self.plan(), cells_for=lambda query: [])

        self.assertEqual([q.provider for q in plan], ["yellow_pages", "google_places"])
        self.assertIsNone(plan[1].cell)


class FetcherTests(unittest.TestCase):
    QUERY = DiscoveryQuery("google_places", "Dentists", "McKinney", region="Texas", country="United States",
                           cell=(33.1, -96.7, 33.2, -96.6))

    @mock.patch.object(discovery_v2, "search_google_places")
    def test_places_become_candidates_and_the_page_token_is_the_cursor(self, search):
        search.return_value = ([BUSINESS], "next-token", None)

        candidates, cursor, error = _google_places_fetch(self.QUERY, "this-token", 20)

        search.assert_called_once_with("Dentists in McKinney, Texas, United States",
                                       rectangle=(33.1, -96.7, 33.2, -96.6), page_token="this-token")
        self.assertEqual((cursor, error), ("next-token", None))
        c = candidates[0]
        self.assertEqual((c.name, c.url, c.phone, c.place_id, c.city), ("Alpha Dental", "https://alphadental.example/", "(972) 555-0100", "ChIJ-1", "McKinney"))
        self.assertTrue(c.structured)
        self.assertEqual((c.rating, c.review_count), (4.8, 132))
        self.assertEqual(c.evidence_urls, ["https://alphadental.example/", "https://maps.google.com/?cid=1"])

    @mock.patch.object(discovery_v2, "search_google_places")
    def test_first_page_has_no_token(self, search):
        search.return_value = ([], None, None)
        _google_places_fetch(self.QUERY, None, 20)
        self.assertIsNone(search.call_args.kwargs["page_token"])

    @mock.patch.object(discovery_v2, "search_google_places", return_value=([], None, "Google Places request limit reached (100 per run)"))
    def test_errors_pass_through(self, _search):
        self.assertEqual(_google_places_fetch(self.QUERY, None, 20), ([], None, "Google Places request limit reached (100 per run)"))

    def test_a_place_without_a_website_uses_its_maps_page_and_asks_for_a_site_lookup(self):
        with_site = _to_source(Candidate("google_places", "A", "https://a.example", "Dentists", "McKinney", structured=True), "c1")
        no_site = _to_source(Candidate("google_places", "B", "https://maps.google.com/?cid=2", "Dentists", "McKinney", structured=True), "c1")

        self.assertIn("official business website", no_site.stitching_instructions)
        self.assertIn("Contact", with_site.stitching_instructions)


class DiscoveryWiringTests(unittest.TestCase):
    CAMPAIGN = CampaignTarget(state="Texas", cities_or_areas=["McKinney"], industries=["Dentists"])

    def test_google_is_skipped_with_a_clear_error_when_there_is_no_key(self):
        with mock.patch.object(discovery_v2, "get_settings", return_value=mock.Mock(GOOGLE_PLACES_API_KEY=None, DISCOVERY_CONCURRENCY=2)):
            sources, metrics = discover_sources_v2(self.CAMPAIGN, 10, 10, DiscoveryOptions(providers=["google_places"]))

        self.assertEqual(sources, [])
        self.assertEqual(metrics.queries_planned, 0)
        self.assertEqual(metrics.provider_errors, {"google_places": 1})

    def test_with_a_key_the_plan_is_expanded_into_cells(self):
        settings = mock.Mock(GOOGLE_PLACES_API_KEY="k", GOOGLE_PLACES_CELL_KM=6.0,
                             GOOGLE_PLACES_MAX_CELLS_PER_LOCATION=25, DISCOVERY_CONCURRENCY=2)
        calls = []

        def fake_google(query, cursor, size):
            calls.append(query.cell)
            return [], None, None

        with mock.patch.object(discovery_v2, "get_settings", return_value=settings), \
                mock.patch.object(discovery_v2, "place_bounds", return_value=MCKINNEY), \
                mock.patch.dict(discovery_v2.__dict__, {"_google_places_fetch": fake_google}):
            _, metrics = discover_sources_v2(self.CAMPAIGN, 10, 10, DiscoveryOptions(providers=["google_places"]))

        self.assertEqual(metrics.queries_planned, 9)
        self.assertEqual(len(calls), 9)
        self.assertTrue(all(cell is not None for cell in calls))

    def test_injected_fetchers_need_no_key(self):
        def fake(query, cursor, size):
            return [Candidate("google_places", "Alpha", "https://alpha.example", query.category, query.location, place_id="p1", structured=True)], None, None

        sources, metrics = discover_sources_v2(
            self.CAMPAIGN, 10, 10, DiscoveryOptions(providers=["google_places"]), {"google_places": fake})

        self.assertEqual([s.source_name for s in sources], ["Alpha"])
        self.assertEqual(metrics.provider_errors, {})


class AddressFilterTests(unittest.TestCase):
    def test_city_is_read_from_a_google_us_address(self):
        self.assertEqual(address_city("5700 Virginia Pkwy #100, McKinney, TX 75071, USA"), "McKinney")
        self.assertEqual(address_city("McKinney, TX 75071, USA"), "McKinney")
        self.assertEqual(address_city("1701 Eldorado Pkwy Ste 210, McKinney, TX 750698022, USA"), "McKinney")  # ZIP+4, no dash
        self.assertEqual(address_city("1 Main St, Plano, TX 75074-1234, USA"), "Plano")
        self.assertIsNone(address_city("McKinney, TX, USA"))  # no ZIP: not the usual shape
        self.assertIsNone(address_city("10 Downing St, London SW1A 2AA, UK"))
        self.assertIsNone(address_city(None))

    def test_a_business_in_another_city_is_outside_the_area(self):
        self.assertTrue(outside_area("100 Main St, Frisco, TX 75034, USA", "McKinney"))
        self.assertFalse(outside_area("100 Main St, McKinney, TX 75069, USA", "McKinney"))

    def test_city_names_compare_loosely_and_ignore_a_state_suffix(self):
        self.assertFalse(outside_area("1 Market St, St. Louis, MO 63101, USA", "Saint Louis"))
        self.assertFalse(outside_area("100 Main St, mckinney, TX 75069, USA", "McKinney, TX"))

    def test_an_address_that_cannot_be_read_is_kept(self):
        self.assertFalse(outside_area("Somewhere unusual", "McKinney"))
        self.assertFalse(outside_area(None, "McKinney"))
        self.assertFalse(outside_area("McKinney, TX, USA", "Frisco"))

    def test_zip_code_searches_match_on_the_zip(self):
        self.assertFalse(outside_area("100 Main St, McKinney, TX 75069, USA", "75069"))
        self.assertTrue(outside_area("100 Main St, Frisco, TX 75034, USA", "75069"))

    @mock.patch.object(discovery_v2, "search_google_places")
    def test_fetcher_marks_other_city_results_and_discovery_drops_them(self, search):
        other = {**BUSINESS, "name": "Frisco Dental", "place_id": "ChIJ-2", "address": "9 Preston Rd, Frisco, TX 75034, USA"}
        mine = {**BUSINESS, "address": "100 Main St, McKinney, TX 75069, USA"}
        search.return_value = ([mine, other], None, None)
        query = DiscoveryQuery("google_places", "Dentists", "McKinney", region="Texas", country="United States")

        candidates, _, _ = _google_places_fetch(query, None, 20)
        self.assertEqual([c.reject_reason for c in candidates], [None, "outside_area"])

        campaign = CampaignTarget(state="Texas", cities_or_areas=["McKinney"], industries=["Dentists"])
        sources, metrics = discover_sources_v2(campaign, 10, 10, DiscoveryOptions(providers=["google_places"]),
                                               {"google_places": lambda q, c, n: _google_places_fetch(q, c, n)})
        self.assertEqual([s.source_name for s in sources], ["Alpha Dental"])
        self.assertEqual(metrics.rejection_counts, {"outside_area": 1})

    @mock.patch.object(discovery_v2, "search_google_places")
    def test_a_statewide_search_has_no_city_to_hold_results_to(self, search):
        search.return_value = ([{**BUSINESS, "address": "9 Preston Rd, Frisco, TX 75034, USA"}], None, None)
        query = DiscoveryQuery("google_places", "Dentists", "Texas", region="", country="United States")

        candidates, _, _ = _google_places_fetch(query, None, 20)

        self.assertIsNone(candidates[0].reject_reason)


class RequestLimitTests(unittest.TestCase):
    CAMPAIGN = CampaignTarget(state="Texas", cities_or_areas=["McKinney", "Frisco"], industries=["Dentists"])

    def test_hitting_the_request_limit_is_not_reported_as_an_error(self):
        def limited(query, cursor, size):
            return [], None, "Google Places request limit reached (100 per run)"

        _, metrics = discover_sources_v2(self.CAMPAIGN, 10, 10, DiscoveryOptions(providers=["google_places"]),
                                         {"google_places": limited})

        self.assertEqual(metrics.provider_errors, {})
        self.assertEqual(metrics.stopped_by_limit, {"google_places": 2})
        self.assertEqual(metrics.queries_executed, 0)  # nothing was sent

    def test_real_errors_are_still_errors(self):
        def broken(query, cursor, size):
            return [], None, "Google Places returned HTTP 403: billing is not enabled"

        _, metrics = discover_sources_v2(self.CAMPAIGN, 10, 10, DiscoveryOptions(providers=["google_places"]),
                                         {"google_places": broken})

        self.assertEqual(metrics.provider_errors, {"google_places": 2})
        self.assertEqual(metrics.stopped_by_limit, {})


class RunLimitOptionTests(unittest.TestCase):
    def test_the_runs_google_limit_is_applied_to_its_usage(self):
        from ibex_api.modules.lead_finder.orchestration import lead_pipeline
        from ibex_api.modules.lead_finder.usage import RunUsage

        campaign = CampaignTarget(state="Texas", cities_or_areas=["McKinney"], industries=["Dentists"])
        usage = RunUsage()
        with mock.patch.object(lead_pipeline, "discover_sources_v2", return_value=([], mock.Mock(enrichment_batches=0, sources_attempted=0, enrichment_errors=0, model_dump=lambda: {}))):
            lead_pipeline.run_sourcing_campaign_v2(campaign, 10, 10, DiscoveryOptions(providers=["google_places"], google_max_requests=7), usage=usage)

        self.assertEqual(usage.limits, {"google_places_requests": 7})

    def test_no_option_means_no_run_limit(self):
        from ibex_api.modules.lead_finder.orchestration import lead_pipeline
        from ibex_api.modules.lead_finder.usage import RunUsage

        campaign = CampaignTarget(state="Texas", cities_or_areas=["McKinney"], industries=["Dentists"])
        usage = RunUsage()
        with mock.patch.object(lead_pipeline, "discover_sources_v2", return_value=([], mock.Mock(enrichment_batches=0, sources_attempted=0, enrichment_errors=0, model_dump=lambda: {}))):
            lead_pipeline.run_sourcing_campaign_v2(campaign, 10, 10, DiscoveryOptions(providers=["google_places"]), usage=usage)

        self.assertEqual(usage.limits, {})

    def test_the_option_is_validated(self):
        from pydantic import ValidationError

        for bad in (0, -5, 501):
            with self.assertRaises(ValidationError):
                DiscoveryOptions(google_max_requests=bad)
        self.assertIsNone(DiscoveryOptions().google_max_requests)
        self.assertEqual(DiscoveryOptions(google_max_requests=50).google_max_requests, 50)


class StoredEndToEndTests(unittest.TestCase):
    def test_everything_from_google_reaches_the_lead_hub_record(self):
        from datetime import datetime, timezone

        from ibex_api.modules.lead_finder import lead_hub
        from ibex_api.modules.lead_finder.schemas import RunSummary

        campaign = CampaignTarget(state="Texas", cities_or_areas=["McKinney"], industries=["Dentists"])
        query = DiscoveryQuery("google_places", "Dentists", "McKinney", region="Texas", country="United States")
        with mock.patch.object(discovery_v2, "search_google_places", return_value=([BUSINESS], None, None)):
            candidates, _, _ = _google_places_fetch(query, None, 20)
        source = _to_source(candidates[0], campaign.campaign_id)
        evidence = {"source": source.model_dump(exclude_none=True), "website": source.url, "pages": []}

        lead = enrichment.rules_lead(evidence, campaign)
        now = datetime.now(timezone.utc)
        summary = RunSummary(run_id="r1", campaign_id=campaign.campaign_id, campaign_name="c", started_at=now,
                             completed_at=now, duration_seconds=1)
        record = lead_hub.web_scraping_lead(lead, campaign, summary)

        self.assertEqual((lead.phone, lead.website, lead.rating, lead.review_count, lead.google_place_id),
                         ("(972) 555-0100", "https://alphadental.example/", 4.8, 132, "ChIJ-1"))
        self.assertEqual(record["phone"], "(972) 555-0100")
        self.assertEqual((record["company"]["rating"], record["company"]["review_count"], record["company"]["google_place_id"]),
                         (4.8, 132, "ChIJ-1"))
        self.assertEqual(record["company"]["website"], "https://alphadental.example/")
        self.assertEqual(record["sourcing"]["google_maps_url"], "https://maps.google.com/?cid=1")
        self.assertEqual(record["sourcing"]["business_status"], "OPERATIONAL")
        self.assertEqual(lead.found_by, ["google_places"])
        self.assertEqual(record["sourcing"]["found_by"], ["google_places"])

    def test_found_by_is_set_from_the_source_even_when_the_model_returns_leads(self):
        merged = LeadSource(source_name="Alpha Dental", url="https://alphadental.example/", why_relevant="t",
                            source_type="yellow_pages", found_by=["yellow_pages", "google_places"], google_place_id="ChIJ-1")
        other = LeadSource(source_name="Beta Dental", url="https://beta.example/", why_relevant="t",
                           source_type="yellow_pages", found_by=["yellow_pages"])
        evidence = [{"source": merged.model_dump(exclude_none=True), "website": merged.url, "pages": []},
                    {"source": other.model_dump(exclude_none=True), "website": other.url, "pages": []}]
        # What a model might return: wrong or missing found_by, and only some identifying fields.
        leads = [
            enrichment.Lead(name="Alpha Dental", google_place_id="ChIJ-1", found_by=["made_up"]),
            enrichment.Lead(name="Beta Dental Group", website="https://www.beta.example/contact"),
            enrichment.Lead(name="Beta Dental", found_by=["made_up"]),
            enrichment.Lead(name="Unknown Place"),
        ]

        enrichment.attach_found_by(leads, evidence)

        self.assertEqual([lead.found_by for lead in leads],
                         [["yellow_pages", "google_places"], ["yellow_pages"], ["yellow_pages"], []])


class MapsPageTests(unittest.TestCase):
    @mock.patch.object(enrichment, "web_search_results", return_value=([], None))
    @mock.patch.object(enrichment, "scrape_contacts")
    def test_a_google_maps_page_is_never_scraped_as_a_listing(self, scrape, _search):
        source = LeadSource(source_name="No Site Dental", url="https://maps.google.com/?cid=2", why_relevant="t",
                            source_type="google_places", city="McKinney", public_phone="972-555-0101")
        campaign = CampaignTarget(state="Texas", cities_or_areas=["McKinney"], industries=["Dentists"])

        evidence = enrichment.gather_evidence(source, campaign, find_decision_makers=False, search_for_emails=False)

        scrape.assert_not_called()
        self.assertIsNone(evidence["website"])
        self.assertEqual(evidence["pages"], [])


class PlaceBoundsTests(unittest.TestCase):
    def setUp(self):
        openstreetmap.place_bounds.cache_clear()
        self.addCleanup(openstreetmap.place_bounds.cache_clear)

    def fake_get(self, payload):
        response = mock.Mock()
        response.json.return_value = payload
        return mock.patch.object(openstreetmap.requests, "get", return_value=response)

    def test_nominatim_bounding_box_is_reordered_to_south_west_north_east(self):
        with self.fake_get([{"boundingbox": ["33.12", "33.27", "-96.76", "-96.58"]}]), \
                mock.patch.object(openstreetmap.time, "sleep"):
            self.assertEqual(openstreetmap.place_bounds("McKinney, Texas, United States"), (33.12, -96.76, 33.27, -96.58))

    def test_an_unknown_place_has_no_bounds(self):
        with self.fake_get([]), mock.patch.object(openstreetmap.time, "sleep"):
            self.assertIsNone(openstreetmap.place_bounds("Nowhereville, Atlantis"))


if __name__ == "__main__":
    unittest.main()
