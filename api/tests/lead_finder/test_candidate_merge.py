import unittest

from ibex_api.modules.lead_finder.orchestration.discovery_v2 import (
    Candidate, _candidate_keys, _merge_candidate, _phone_key, discover_sources_v2, select_candidates,
)
from ibex_api.modules.lead_finder.schemas import CampaignTarget, DiscoveryOptions

CAMPAIGN = CampaignTarget(state="Texas", cities_or_areas=["McKinney"], industries=["Dentists"])


def yp(name="Alpha Dental", phone="(972) 555-0100", url="https://www.yellowpages.com/mckinney-tx/mip/alpha-1", **kw):
    return Candidate("yellow_pages", name, url, "Dentists", "McKinney", phone=phone, structured=True,
                     business_types=["General Dentistry"], evidence_urls=[url], **kw)


def google(name="Alpha Dental", phone="972-555-0100", url="https://alphadental.example/", place_id="ChIJ-1", **kw):
    return Candidate("google_places", name, url, "Dentists", "McKinney", phone=phone, place_id=place_id, structured=True,
                     maps_url="https://maps.google.com/?cid=1", rating=4.8, review_count=132,
                     business_types=["dentist"], evidence_urls=[url, "https://maps.google.com/?cid=1"], **kw)


def run(*per_provider):
    """per_provider: [(provider, [candidates])...] in priority order."""
    fetchers = {provider: (lambda items: lambda query, cursor, size: (list(items), None, None))(items)
                for provider, items in per_provider}
    options = DiscoveryOptions(providers=[provider for provider, _ in per_provider], max_pages_per_query=1)
    return discover_sources_v2(CAMPAIGN, 50, 50, options, fetchers)


class KeyTests(unittest.TestCase):
    def test_phone_formats_become_one_key(self):
        keys = {_phone_key(p) for p in ("(972) 555-0100", "972-555-0100", "+1 972 555 0100", "1-972-555-0100", "9725550100")}
        self.assertEqual(keys, {"phone:9725550100"})

    def test_invalid_numbers_make_no_key(self):
        for bad in (None, "", "555-0100", "123-456-7890", "(072) 555-0100", "call us"):
            self.assertIsNone(_phone_key(bad))

    def test_a_google_place_is_known_by_place_and_phone_but_not_by_website(self):
        self.assertEqual(_candidate_keys(google()), ["place:ChIJ-1", "phone:9725550100"])

    def test_a_listing_without_a_place_id_is_known_by_phone_and_website_or_name(self):
        self.assertEqual(_candidate_keys(yp(url="https://alphadental.example/")), ["phone:9725550100", "domain:alphadental.example"])
        self.assertEqual(_candidate_keys(yp()), ["phone:9725550100", "name:alphadental:mckinney"])


class MergeTests(unittest.TestCase):
    def test_the_same_business_from_two_sources_is_one_source_with_both_sets_of_data(self):
        sources, metrics = run(("yellow_pages", [yp()]), ("google_places", [google()]))

        self.assertEqual(len(sources), 1)
        source = sources[0]
        self.assertEqual(source.google_place_id, "ChIJ-1")
        self.assertEqual((source.rating, source.review_count), (4.8, 132))
        self.assertEqual(source.url, "https://alphadental.example/")  # own site replaces the directory page
        self.assertEqual(source.public_phone, "(972) 555-0100")
        self.assertEqual(set(source.business_types), {"General Dentistry", "dentist"})
        self.assertIn("https://www.yellowpages.com/mckinney-tx/mip/alpha-1", source.evidence_urls)
        self.assertEqual(metrics.rejection_counts, {"duplicate_across_sources": 1})
        self.assertEqual(metrics.unique_candidates, 1)

    def test_order_does_not_matter(self):
        sources, _ = run(("google_places", [google()]), ("yellow_pages", [yp()]))

        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].google_place_id, "ChIJ-1")
        self.assertEqual(sources[0].url, "https://alphadental.example/")
        self.assertIn("General Dentistry", sources[0].business_types)

    def test_a_merged_business_is_found_again_by_its_new_identity(self):
        # Yellow Pages (phone A) + Google (phone A, place 1) merge; a second Google
        # page repeating place 1 with another phone is still the same business.
        sources, metrics = run(("yellow_pages", [yp()]), ("google_places", [google(), google(phone="972-555-0999")]))

        self.assertEqual(len(sources), 1)
        # both repeats are of a business first seen on Yellow Pages
        self.assertEqual(metrics.rejection_counts, {"duplicate_across_sources": 2})

    def test_different_phones_and_places_stay_separate(self):
        sources, _ = run(("yellow_pages", [yp()]), ("google_places", [google(name="Beta Dental", phone="972-555-0200", url="https://beta.example/", place_id="ChIJ-2")]))
        self.assertEqual(sorted(s.source_name for s in sources), ["Alpha Dental", "Beta Dental"])

    def test_chain_branches_sharing_a_website_stay_separate(self):
        mckinney = google(name="Chain Dental McKinney", phone="972-555-0301", url="https://chain.example/", place_id="ChIJ-A")
        frisco = google(name="Chain Dental Frisco", phone="972-555-0302", url="https://chain.example/", place_id="ChIJ-B")

        sources, _ = run(("google_places", [mckinney, frisco]))

        self.assertEqual(len(sources), 2)

    def test_a_listing_with_no_phone_still_merges_on_website(self):
        a = yp(phone=None, url="https://alphadental.example/")
        b = Candidate("openstreetmap", "Alpha Dental", "https://alphadental.example/", "Dentists", "McKinney", structured=True)

        sources, metrics = run(("yellow_pages", [a]), ("openstreetmap", [b]))

        self.assertEqual(len(sources), 1)
        self.assertEqual(metrics.rejection_counts, {"duplicate_across_sources": 1})

    def test_a_candidate_knows_its_own_source_and_a_merge_adds_the_other(self):
        self.assertEqual(yp().found_by, ["yellow_pages"])
        self.assertEqual(google().found_by, ["google_places"])

        sources, _ = run(("yellow_pages", [yp()]), ("google_places", [google()]))
        self.assertEqual(sources[0].found_by, ["yellow_pages", "google_places"])

        sources, _ = run(("google_places", [google()]), ("yellow_pages", [yp()]))
        self.assertEqual(sources[0].found_by, ["google_places", "yellow_pages"])

    def test_a_business_found_by_one_source_lists_only_that_source(self):
        sources, _ = run(("yellow_pages", [yp(name="Solo Dental", phone="972-555-0777")]), ("google_places", [google()]))
        by_name = {s.source_name: s.found_by for s in sources}
        self.assertEqual(by_name["Solo Dental"], ["yellow_pages"])
        self.assertEqual(by_name["Alpha Dental"], ["google_places"])

    def test_the_same_source_twice_is_not_listed_twice(self):
        sources, _ = run(("google_places", [google(), google()]))
        self.assertEqual(sources[0].found_by, ["google_places"])

    def test_merge_keeps_existing_values_and_only_fills_gaps(self):
        existing = yp(phone="972-555-0100", address="1 Main St")
        other = google(phone="972-555-0100")
        other.address = "999 Other Rd"

        _merge_candidate(existing, other)

        self.assertEqual(existing.address, "1 Main St")  # not overwritten
        self.assertEqual(existing.place_id, "ChIJ-1")  # gap filled


EXCHANGE = {"yellow_pages": "555", "google_places": "556", "openstreetmap": "557"}


def many(provider, n, prefix):
    # each source gets its own phone numbers, so they are different businesses
    return [Candidate(provider, f"{prefix}{i}", f"https://{prefix}{i}.example/", "Dentists", "McKinney", phone=f"972-{EXCHANGE[provider]}-{i:04d}",
                      place_id=f"{prefix}{i}" if provider == "google_places" else None, structured=True) for i in range(n)]


class FairShareTests(unittest.TestCase):
    def found_by_google(self, candidates):
        return [c for c in candidates if "google_places" in c.found_by]

    def test_free_sources_listed_first_do_not_crowd_out_google(self):
        candidates = many("yellow_pages", 30, "yp") + many("google_places", 20, "g")

        chosen = select_candidates(candidates, 15)

        self.assertEqual(len(chosen), 15)
        self.assertEqual(len(self.found_by_google(chosen)), 8)  # half, rounded up
        self.assertEqual(len([c for c in chosen if c.provider == "yellow_pages"]), 7)

    def test_without_a_paid_source_the_first_found_win_as_before(self):
        candidates = many("yellow_pages", 30, "yp") + many("openstreetmap", 20, "osm")

        chosen = select_candidates(candidates, 15)

        self.assertEqual([c.name for c in chosen], [f"yp{i}" for i in range(15)])

    def test_when_google_found_few_the_free_sources_fill_the_rest(self):
        candidates = many("yellow_pages", 30, "yp") + many("google_places", 3, "g")

        chosen = select_candidates(candidates, 15)

        self.assertEqual(len(chosen), 15)
        self.assertEqual(len(self.found_by_google(chosen)), 3)

    def test_everything_is_kept_when_there_is_room(self):
        candidates = many("yellow_pages", 5, "yp") + many("google_places", 5, "g")
        self.assertEqual(select_candidates(candidates, 15), candidates)

    def test_a_business_both_sources_found_counts_as_google(self):
        merged = yp(name="Both Dental")
        _merge_candidate(merged, google(name="Both Dental"))
        candidates = [merged] + many("yellow_pages", 30, "yp")

        chosen = select_candidates(candidates, 10)

        self.assertIn(merged, chosen)

    def test_the_order_of_the_chosen_businesses_is_kept(self):
        candidates = many("yellow_pages", 30, "yp") + many("google_places", 20, "g")
        chosen = select_candidates(candidates, 15)
        self.assertEqual(chosen, [c for c in candidates if c in chosen])

    def test_discovery_applies_the_share(self):
        sources, _ = run(("yellow_pages", many("yellow_pages", 30, "yp")), ("google_places", many("google_places", 20, "g")))
        self.assertEqual(len(sources), 50)  # run() asks for 50: everything fits

        options = DiscoveryOptions(providers=["yellow_pages", "google_places"], max_pages_per_query=1)
        fetchers = {"yellow_pages": lambda q, c, n: (many("yellow_pages", 30, "yp"), None, None),
                    "google_places": lambda q, c, n: (many("google_places", 20, "g"), None, None)}
        sources, _ = discover_sources_v2(CAMPAIGN, 15, 10, options, fetchers)
        self.assertEqual(len(sources), 15)
        self.assertEqual(len([s for s in sources if "google_places" in s.found_by]), 8)


class ErrorSampleTests(unittest.TestCase):
    def test_the_first_error_message_is_kept_so_a_person_can_see_why(self):
        def failing(query, cursor, size):
            return [], None, "Google Places returned HTTP 503: The service is currently unavailable."

        _, metrics = discover_sources_v2(CAMPAIGN, 10, 10, DiscoveryOptions(providers=["google_places"]), {"google_places": failing})

        self.assertEqual(metrics.provider_errors, {"google_places": 1})
        self.assertEqual(metrics.provider_error_samples, {"google_places": "Google Places returned HTTP 503: The service is currently unavailable."})


if __name__ == "__main__":
    unittest.main()
