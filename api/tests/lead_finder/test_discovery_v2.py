import unittest
from unittest.mock import patch

from ibex_api.modules.lead_finder.orchestration.discovery_v2 import Candidate, build_discovery_plan, discover_sources_v2
from ibex_api.modules.lead_finder.orchestration.lead_pipeline import run_sourcing_campaign_v2
from ibex_api.modules.lead_finder.schemas import CampaignTarget, DiscoveryMetrics, DiscoveryOptions, Lead, LeadSource


class DiscoveryV2Tests(unittest.TestCase):
    def test_plan_covers_each_location_category_and_provider(self):
        campaign = CampaignTarget(
            cities_or_areas=["Irvine", "Tustin"],
            industries=["Restaurants"],
            subcategories=["Coffee shops"],
        )
        options = DiscoveryOptions(providers=["openstreetmap", "yellow_pages"], max_queries=20)

        plan = build_discovery_plan(campaign, options)

        self.assertEqual(len(plan), 8)
        self.assertEqual({item.location for item in plan}, {"Irvine", "Tustin"})
        self.assertEqual({item.category for item in plan}, {"Restaurants", "Coffee shops"})

    def test_discovery_deduplicates_and_reports_rejections(self):
        campaign = CampaignTarget(cities_or_areas=["Irvine"], industries=["Restaurants"])
        options = DiscoveryOptions(
            providers=["yellow_pages"],
            oversampling_factor=3,
            max_queries=5,
            results_per_query=10,
            max_pages_per_query=1,
        )

        def fake_fetcher(query, page, page_size):
            return [
                Candidate("yellow_pages", "Alpha Cafe", "https://yellowpages.com/irvine-ca/mip/alpha", query.category, query.location),
                Candidate("yellow_pages", "Beta Cafe", "https://yellowpages.com/irvine-ca/mip/beta", query.category, query.location),
                Candidate("yellow_pages", "Alpha Cafe", "https://yellowpages.com/irvine-ca/mip/alpha-2", query.category, query.location),
                Candidate("yellow_pages", "", "https://yellowpages.com/irvine-ca/mip/missing", query.category, query.location),
            ], None, None

        sources, metrics = discover_sources_v2(
            campaign,
            source_count=10,
            lead_count=3,
            options=options,
            provider_fetchers={"yellow_pages": fake_fetcher},
        )

        self.assertEqual([source.source_name for source in sources], ["Alpha Cafe", "Beta Cafe"])
        self.assertEqual(metrics.raw_candidates, 4)
        self.assertEqual(metrics.unique_candidates, 2)
        self.assertEqual(metrics.rejection_counts, {"duplicate": 1, "missing_name": 1})
        self.assertTrue(metrics.exhausted_before_target)

    def test_candidates_with_a_place_id_are_distinct_by_it(self):
        campaign = CampaignTarget(cities_or_areas=["Irvine"], industries=["Restaurants"])
        options = DiscoveryOptions(providers=["openstreetmap"], max_pages_per_query=1)

        def fake_fetcher(query, page, page_size):
            return [
                Candidate("openstreetmap", "One", "https://google.com/maps/one", query.category, query.location, place_id="one"),
                Candidate("openstreetmap", "Two", "https://google.com/maps/two", query.category, query.location, place_id="two"),
            ], None, None

        sources, metrics = discover_sources_v2(
            campaign, 10, 2, options, {"openstreetmap": fake_fetcher}
        )

        self.assertEqual(len(sources), 2)
        self.assertEqual(metrics.unique_candidates, 2)

    def test_custom_provider_uses_the_standard_source_contract_and_deduplication(self):
        campaign = CampaignTarget(cities_or_areas=["Irvine"], industries=["Restaurants"])
        options = DiscoveryOptions(providers=["new_public_source"], max_pages_per_query=1)

        def fake_fetcher(query, page, page_size):
            candidate = Candidate(
                query.provider,
                "Example Cafe",
                "https://example.test/contact",
                query.category,
                query.location,
            )
            return [candidate, candidate], None, None

        sources, metrics = discover_sources_v2(
            campaign, 10, 2, options, {"new_public_source": fake_fetcher}
        )

        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].source_type, "new_public_source")
        self.assertEqual(set(sources[0].model_dump()), set(LeadSource.model_fields))
        self.assertEqual(metrics.rejection_counts, {"duplicate": 1})

    def test_searches_name_the_state_with_the_city(self):
        campaign = CampaignTarget(state="California", cities_or_areas=["Irvine"], industries=["Dentists"])
        plan = build_discovery_plan(campaign, DiscoveryOptions(providers=["openstreetmap"]))
        self.assertEqual(plan[0].place, "Irvine, California")
        statewide = build_discovery_plan(CampaignTarget(state="California", industries=["Dentists"]),
                                         DiscoveryOptions(providers=["openstreetmap"]))
        self.assertEqual(statewide[0].place, "California")

    def test_directory_entries_skip_the_listicle_filter_but_web_results_do_not(self):
        campaign = CampaignTarget(cities_or_areas=["Irvine"], industries=["Dentists"])

        def fake_fetcher(query, page, page_size):
            return [
                # A real business whose name merely starts with "Best".
                Candidate(query.provider, "Best Smile Dental", "https://bestsmile.com", query.category, query.location,
                          phone="(949) 555-0100", structured=query.provider == "yellow_pages"),
            ], None, None

        sources, metrics = discover_sources_v2(
            campaign, 10, 2, DiscoveryOptions(providers=["yellow_pages", "web_search"], max_pages_per_query=1),
            {"yellow_pages": fake_fetcher, "web_search": fake_fetcher},
        )

        self.assertEqual([(s.source_name, s.source_type) for s in sources], [("Best Smile Dental", "yellow_pages")])
        self.assertEqual(metrics.rejection_counts, {"list_or_article": 1})

    def test_lists_articles_and_aggregators_are_rejected(self):
        campaign = CampaignTarget(cities_or_areas=["Irvine"], industries=["Restaurants"])
        titles = [
            ("THE 10 BEST Restaurants in Irvine (Updated 2026)", "https://www.tripadvisor.com/Restaurants-g32557"),
            ("Top 20 Best Restaurants near me", "https://example-food-blog.com/top-20"),
            ("Restaurants in Irvine, CA", "https://www.irvinechamber.com/list/restaurants"),
            ("Meet Jennifer Cahill | Hair Stylist", "https://shoutoutdfw.com/meet-jennifer-cahill"),
            ("Andrei's Restaurant", "http://andreisrestaurant.com/"),
        ]

        def fake_fetcher(query, page, page_size):
            return [Candidate("web_search", t, u, query.category, query.location) for t, u in titles], None, None

        sources, metrics = discover_sources_v2(
            campaign, 10, 5, DiscoveryOptions(providers=["web_search"], max_pages_per_query=1),
            {"web_search": fake_fetcher},
        )

        self.assertEqual([s.source_name for s in sources], ["Andrei's Restaurant"])
        self.assertEqual(metrics.rejection_counts, {"list_or_article": 4})

    def test_map_results_are_never_treated_as_lists(self):
        campaign = CampaignTarget(cities_or_areas=["Irvine"], industries=["Restaurants"])

        def fake_maps(query, page, page_size):
            return [Candidate("web_search", "Best Thai Kitchen", "https://www.facebook.com/bestthai",
                              query.category, query.location, place_id="ChIJ1")], None, None

        sources, _ = discover_sources_v2(
            campaign, 10, 5, DiscoveryOptions(providers=["web_search"], max_pages_per_query=1),
            {"web_search": fake_maps},
        )

        self.assertEqual([s.source_name for s in sources], ["Best Thai Kitchen"])

    def test_stop_ends_discovery_before_any_search(self):
        campaign = CampaignTarget(cities_or_areas=["Irvine"], industries=["Restaurants"])
        calls = []

        def fetcher(query, page, page_size):
            calls.append(query)
            return [], None, None

        sources, _ = discover_sources_v2(
            campaign, 10, 5, DiscoveryOptions(providers=["web_search"]), {"web_search": fetcher},
            should_stop=lambda: True,
        )

        self.assertEqual((sources, calls), ([], []))

    def test_higher_priority_sources_fill_the_target_first(self):
        campaign = CampaignTarget(cities_or_areas=["Irvine"], industries=["Dentists"])

        def slow_osm(query, page, page_size):
            import time
            time.sleep(0.05)  # finishes after the web search
            return [Candidate("openstreetmap", f"Place {i}", f"https://place{i}.com", query.category,
                              query.location, place_id=f"p{i}") for i in range(3)], None, None

        def fast_web(query, page, page_size):
            return [Candidate("web_search", f"Web {i}", f"https://web{i}.com", query.category,
                              query.location) for i in range(3)], None, None

        sources, _ = discover_sources_v2(
            campaign, 3, 3, DiscoveryOptions(providers=["openstreetmap", "web_search"], oversampling_factor=1,
                                             max_pages_per_query=1),
            {"openstreetmap": slow_osm, "web_search": fast_web},
        )

        self.assertEqual([s.source_name for s in sources], ["Place 0", "Place 1", "Place 2"])

    @patch("ibex_api.modules.lead_finder.orchestration.lead_pipeline.enrich_sources")
    @patch("ibex_api.modules.lead_finder.orchestration.lead_pipeline.discover_sources_v2")
    def test_v2_enriches_sources_in_bounded_batches(self, discover_mock, pull_mock):
        campaign = CampaignTarget(cities_or_areas=["Irvine"], industries=["Restaurants"])
        sources = [
            LeadSource(source_name=f"Business {index}", url=f"https://b{index}.example", why_relevant="test")
            for index in range(5)
        ]
        metrics = DiscoveryMetrics(
            requested_sources=5,
            requested_leads=4,
            raw_candidate_target=15,
            unique_candidates=5,
            sources_selected=5,
        )
        discover_mock.return_value = (sources, metrics)
        pull_mock.side_effect = lambda batch, count, target, *_: [
            Lead(name=source.source_name, website=source.url, phone=f"555-010{index}")
            for index, source in enumerate(batch[:count])
        ]

        _, leads, summary, result_metrics = run_sourcing_campaign_v2(
            campaign,
            source_count=5,
            lead_count=4,
            discovery_options=DiscoveryOptions(enrichment_batch_size=2, enrichment_concurrency=1),
        )

        self.assertEqual(len(leads), 4)
        self.assertEqual(pull_mock.call_count, 2)
        self.assertEqual(result_metrics.enrichment_batches, 2)
        self.assertEqual(result_metrics.sources_attempted, 4)
        self.assertEqual(summary.discovery_metrics["enrichment_batches"], 2)

    def _five_sources(self, discover_mock):
        sources = [
            LeadSource(source_name=f"Business {index}", url=f"https://b{index}.example", why_relevant="test")
            for index in range(5)
        ]
        discover_mock.return_value = (
            sources,
            DiscoveryMetrics(requested_sources=5, requested_leads=4, raw_candidate_target=5),
        )
        return sources

    @patch("ibex_api.modules.lead_finder.orchestration.lead_pipeline.enrich_sources")
    @patch("ibex_api.modules.lead_finder.orchestration.lead_pipeline.discover_sources_v2")
    def test_v2_runs_enrichment_batches_in_parallel_and_reports_progress(self, discover_mock, pull_mock):
        self._five_sources(discover_mock)
        pull_mock.side_effect = lambda batch, count, target, *_: [
            Lead(name=source.source_name, website=source.url) for source in batch[:count]
        ]
        events = []

        _, leads, summary, metrics = run_sourcing_campaign_v2(
            CampaignTarget(cities_or_areas=["Irvine"], industries=["Restaurants"]),
            source_count=5,
            lead_count=5,
            discovery_options=DiscoveryOptions(enrichment_batch_size=2, enrichment_concurrency=3),
            progress=events.append,
        )

        self.assertEqual(pull_mock.call_count, 3)
        self.assertEqual(metrics.sources_attempted, 5)
        self.assertEqual(len(leads), 5)
        enriching = [event for event in events if event["stage"] == "enriching"]
        self.assertEqual(enriching[-1]["batches_done"], 3)
        self.assertEqual(enriching[-1]["leads_found"], 5)
        self.assertIn("total_cost_usd", summary.usage)

    @patch("ibex_api.modules.lead_finder.orchestration.lead_pipeline.enrich_sources")
    @patch("ibex_api.modules.lead_finder.orchestration.lead_pipeline.discover_sources_v2")
    def test_v2_keeps_leads_when_one_batch_fails(self, discover_mock, pull_mock):
        self._five_sources(discover_mock)

        def pull(batch, count, target, *_):
            if batch[0].source_name == "Business 0":
                raise RuntimeError("rate limited")
            return [Lead(name=source.source_name, website=source.url) for source in batch[:count]]

        pull_mock.side_effect = pull
        _, leads, _, metrics = run_sourcing_campaign_v2(
            CampaignTarget(cities_or_areas=["Irvine"], industries=["Restaurants"]),
            source_count=5,
            lead_count=5,
            discovery_options=DiscoveryOptions(enrichment_batch_size=2, enrichment_concurrency=3),
        )

        self.assertEqual(metrics.enrichment_errors, 1)
        self.assertEqual(len(leads), 3)

    @patch("ibex_api.modules.lead_finder.orchestration.lead_pipeline.enrich_sources", side_effect=RuntimeError("no key"))
    @patch("ibex_api.modules.lead_finder.orchestration.lead_pipeline.discover_sources_v2")
    def test_v2_raises_when_every_batch_fails(self, discover_mock, _pull_mock):
        self._five_sources(discover_mock)
        with self.assertRaises(RuntimeError):
            run_sourcing_campaign_v2(
                CampaignTarget(cities_or_areas=["Irvine"], industries=["Restaurants"]),
                source_count=5,
                lead_count=5,
                discovery_options=DiscoveryOptions(enrichment_batch_size=2),
            )


if __name__ == "__main__":
    unittest.main()
