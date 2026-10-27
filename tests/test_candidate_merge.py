import unittest

from orchestration.discovery_v2 import (
    Candidate, _candidate_keys, _merge_candidate, _phone_key, discover_sources_v2,
)
from schemas import CampaignTarget, DiscoveryOptions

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

    def test_merge_keeps_existing_values_and_only_fills_gaps(self):
        existing = yp(phone="972-555-0100", address="1 Main St")
        other = google(phone="972-555-0100")
        other.address = "999 Other Rd"

        _merge_candidate(existing, other)

        self.assertEqual(existing.address, "1 Main St")  # not overwritten
        self.assertEqual(existing.place_id, "ChIJ-1")  # gap filled


if __name__ == "__main__":
    unittest.main()
