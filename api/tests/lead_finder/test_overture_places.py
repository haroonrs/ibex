"""Overture Maps discovery: category matching, the quality filters, and the
candidates it hands to discovery. Uses a small local parquet file shaped like
the Overture places data, so no network is needed."""

import os
import tempfile
import unittest
from unittest.mock import patch

import duckdb

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.orchestration import discovery_v2
from ibex_api.modules.lead_finder.tools import overture_places

# Irvine, roughly: (south, west, north, east)
IRVINE = (33.61, -117.86, 33.76, -117.69)


def _row(name, *, lon=-117.8, lat=33.68, primary="restaurant", hierarchy=("food_and_drink", "restaurant"),
         phones=None, websites=None, emails=None, locality="Irvine", confidence=0.95, status="open", pid=None):
    return {
        "id": pid or name.lower().replace(" ", "-"), "name": name, "lon": lon, "lat": lat, "primary": primary,
        "hierarchy": list(hierarchy), "phones": phones, "websites": websites, "emails": emails,
        "locality": locality, "confidence": confidence, "status": status,
    }


ROWS = [
    _row("Acme Grill", phones=["+19495550100"], websites=["https://acme.example/?utm_source=x&a=1"], emails=["hi@acme.example"]),
    _row("Phone Only Diner", phones=["+19495550101"]),
    _row("Indian Palace", primary="indian_restaurant", hierarchy=("food_and_drink", "restaurant", "indian_restaurant"),
         phones=["+19495550102"]),
    _row("Closed Cafe Grill", phones=["+19495550103"], status="permanently_closed"),
    _row("Low Confidence Grill", phones=["+19495550104"], confidence=0.3),
    _row("No Contact Grill"),
    _row("Shortener Grill", phones=["+19495550105"], websites=["https://bit.ly/abc"]),
    _row("Facebook Grill", websites=["https://www.facebook.com/facebookgrill"]),
    _row("Foreign Email Grill", phones=["+19495550106"], emails=["orders@foreign.com.my"]),
    _row("Tustin Grill", phones=["+19495550107"], locality="Tustin"),
    _row("Far Away Grill", phones=["+12125550100"], lon=-73.9, lat=40.7),
    _row("Smile Dental", primary="dental_clinic", hierarchy=("health_care", "dental_clinic"), phones=["+19495550108"]),
    _row("Quirky Axe Throwing", primary="axe_throwing_venue", hierarchy=("arts_and_entertainment", "axe_throwing_venue"),
         phones=["+19495550109"]),
]


def _write_parquet(path):
    con = duckdb.connect()
    con.execute(
        """CREATE TABLE places (
            id VARCHAR, confidence DOUBLE, websites VARCHAR[], emails VARCHAR[], phones VARCHAR[],
            addresses STRUCT(freeform VARCHAR, locality VARCHAR, postcode VARCHAR, region VARCHAR, country VARCHAR)[],
            names STRUCT("primary" VARCHAR), operating_status VARCHAR, basic_category VARCHAR,
            taxonomy STRUCT("primary" VARCHAR, hierarchy VARCHAR[]),
            bbox STRUCT(xmin DOUBLE, xmax DOUBLE, ymin DOUBLE, ymax DOUBLE))"""
    )
    for r in ROWS:
        con.execute(
            "INSERT INTO places VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                r["id"], r["confidence"], r["websites"], r["emails"], r["phones"],
                [{"freeform": "1 Main St", "locality": r["locality"], "postcode": "92618", "region": "CA", "country": "US"}],
                {"primary": r["name"]}, r["status"], r["primary"],
                {"primary": r["primary"], "hierarchy": r["hierarchy"]},
                {"xmin": r["lon"], "xmax": r["lon"], "ymin": r["lat"], "ymax": r["lat"]},
            ],
        )
    con.execute(f"COPY places TO '{path}' (FORMAT PARQUET)")
    con.close()


class CategoryFilterTests(unittest.TestCase):
    def test_known_industries_map_to_overture_categories(self):
        self.assertEqual(overture_places.category_filter("Restaurants"), (["restaurant"], None))
        self.assertIn("dental_clinic", overture_places.category_filter("Orthodontists")[0])
        self.assertEqual(overture_places.category_filter("Chiropractors")[0], ["chiropractic"])

    def test_cuisine_word_becomes_a_qualifier(self):
        terms, qualifier = overture_places.category_filter("Indian restaurants")
        self.assertEqual((terms, qualifier), (["restaurant"], "indian"))

    def test_unknown_industry_has_no_names(self):
        self.assertEqual(overture_places.category_filter("Axe throwing"), ([], None))

    def test_carpet_is_not_a_pet_store(self):
        self.assertNotEqual(overture_places.category_filter("Carpet cleaning")[0], ["pet_store"])


class CleanTests(unittest.TestCase):
    def test_website_tracking_parameters_removed(self):
        self.assertEqual(
            overture_places.clean_website("https://acme.example/?utm_source=x&a=1"), "https://acme.example/?a=1"
        )

    def test_not_a_business_website(self):
        for url in ("https://bit.ly/abc", "https://www.facebook.com/x", "http://t.co/1", ""):
            self.assertIsNone(overture_places.clean_website(url))

    def test_foreign_email_only_dropped_for_us(self):
        self.assertIsNone(overture_places.clean_email("a@b.com.my", us_only=True))
        self.assertEqual(overture_places.clean_email("a@b.com.my", us_only=False), "a@b.com.my")
        self.assertEqual(overture_places.clean_email("A@B.com", us_only=True), "a@b.com")


class SearchOvertureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.path = os.path.join(cls.dir.name, "places.parquet")
        _write_parquet(cls.path)

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def setUp(self):
        env = patch.dict("os.environ", {"OVERTURE_PLACES_PATH": self.path})
        env.start()
        self.addCleanup(env.stop)
        get_settings.cache_clear()
        self.addCleanup(get_settings.cache_clear)
        bounds = patch.object(overture_places, "place_bounds", return_value=IRVINE)
        bounds.start()
        self.addCleanup(bounds.stop)

    def _names(self, category="Restaurants", place="Irvine, California", **kw):
        businesses, error = overture_places.search_overture(category, place, **kw)
        self.assertIsNone(error)
        return {b["name"]: b for b in businesses}

    def test_keeps_only_usable_businesses_in_the_city(self):
        found = self._names()
        self.assertEqual(
            set(found),
            {"Acme Grill", "Phone Only Diner", "Indian Palace", "Shortener Grill", "Facebook Grill", "Foreign Email Grill"}
            - {"Facebook Grill"},  # no phone/email left once its social page is dropped
        )

    def test_drops_closed_low_confidence_other_city_and_far_away(self):
        found = self._names()
        for name in ("Closed Cafe Grill", "Low Confidence Grill", "No Contact Grill", "Tustin Grill", "Far Away Grill",
                     "Smile Dental"):
            self.assertNotIn(name, found)

    def test_cleans_fields(self):
        found = self._names()
        self.assertEqual(found["Acme Grill"]["website"], "https://acme.example/?a=1")
        self.assertIsNone(found["Shortener Grill"]["website"])
        self.assertEqual(found["Shortener Grill"]["phone"], "+19495550105")
        self.assertIsNone(found["Foreign Email Grill"]["email"])
        self.assertEqual(found["Acme Grill"]["address"], "1 Main St, Irvine, CA 92618")
        self.assertTrue(found["Acme Grill"]["map_url"].startswith("https://explore.overturemaps.org/#17/"))

    def test_most_contact_details_first(self):
        businesses, _ = overture_places.search_overture("Restaurants", "Irvine, California")
        self.assertEqual(businesses[0]["name"], "Acme Grill")

    def test_cuisine_qualifier_narrows_to_that_cuisine(self):
        self.assertEqual(set(self._names("Indian restaurants")), {"Indian Palace"})

    def test_dentists(self):
        self.assertEqual(set(self._names("Dentists")), {"Smile Dental"})

    def test_unknown_industry_matches_by_its_main_word(self):
        self.assertEqual(set(self._names("Axe throwing")), {"Quirky Axe Throwing"})

    def test_a_state_is_too_large_to_search(self):
        with patch.object(overture_places, "place_bounds", return_value=(32.0, -124.0, 42.0, -114.0)):
            self.assertEqual(overture_places.search_overture("Restaurants", "California"), ([], None))

    def test_unknown_place_is_not_an_error(self):
        with patch.object(overture_places, "place_bounds", return_value=None):
            self.assertEqual(overture_places.search_overture("Restaurants", "Nowhereville"), ([], None))

    def test_query_failure_is_reported_not_raised(self):
        with patch.dict("os.environ", {"OVERTURE_PLACES_PATH": "/nonexistent/*.parquet"}):
            get_settings.cache_clear()
            businesses, error = overture_places.search_overture("Restaurants", "Irvine, California")
        self.assertEqual(businesses, [])
        self.assertTrue(error.startswith("Overture query failed"))

    def test_discovery_candidates(self):
        query = discovery_v2.DiscoveryQuery("overture", "Restaurants", "Irvine", region="California", country="United States")
        candidates, cursor, error = discovery_v2._overture_fetch(query, None, 10)
        self.assertIsNone(error)
        self.assertIsNone(cursor)
        by_name = {c.name: c for c in candidates}
        acme = by_name["Acme Grill"]
        self.assertEqual((acme.provider, acme.structured, acme.phone), ("overture", True, "+19495550100"))
        self.assertEqual(acme.url, "https://acme.example/?a=1")
        # No website of its own: a directory-style reference page, not a business site.
        diner = by_name["Phone Only Diner"]
        self.assertTrue(diner.url.startswith("https://explore.overturemaps.org/"))
        self.assertFalse(discovery_v2._is_own_site(diner.url))


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        overture_places._release_cache = None
        self.addCleanup(setattr, overture_places, "_release_cache", None)
        get_settings.cache_clear()
        self.addCleanup(get_settings.cache_clear)

    def test_newest_release_is_used(self):
        response = unittest_response(
            "<Prefix>release/2026-09-23.0/</Prefix><Prefix>release/2026-10-21.0/</Prefix><Prefix>release/2026-09-23.1/</Prefix>"
        )
        with patch.object(overture_places.requests, "get", return_value=response):
            self.assertEqual(overture_places.latest_release(), "2026-10-21.0")

    def test_falls_back_when_the_lookup_fails(self):
        with patch.object(overture_places.requests, "get", side_effect=overture_places.requests.ConnectionError("x")):
            self.assertEqual(overture_places.latest_release(), overture_places.FALLBACK_RELEASE)


def unittest_response(text):
    from unittest.mock import MagicMock

    response = MagicMock()
    response.text = text
    response.raise_for_status.return_value = None
    return response


if __name__ == "__main__":
    unittest.main()
