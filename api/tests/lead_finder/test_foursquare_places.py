"""Foursquare OS Places discovery: the city query (run against a small fake of
Foursquare's table), category matching, the quality filters, the per-city cache,
and the candidates it hands to discovery. No token or network is needed."""

import unittest
from unittest.mock import patch

import duckdb

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.orchestration import discovery_v2
from ibex_api.modules.lead_finder.tools import foursquare_places as fsq

TOKEN = "s3cret-token-value"


def _place(pid, name, labels, *, tel=None, website=None, email=None, refreshed="2026-09-01", locality="Irvine",
           region="CA", postcode="92618", address="1 Main St"):
    return {
        "fsq_place_id": pid, "name": name, "tel": tel, "website": website, "email": email, "address": address,
        "locality": locality, "region": region, "postcode": postcode, "date_refreshed": refreshed, "labels": labels,
    }


ROWS = [
    _place("a", "Acme Grill", "Dining and Drinking > Restaurant > American Restaurant", tel="(949) 555-0100",
           website="https://acme.example/?utm_source=x", email="hi@acme.example", refreshed="2026-10-01"),
    _place("b", "Phone Only Diner", "Dining and Drinking > Restaurant", tel="(949) 555-0101", refreshed="2026-10-05"),
    _place("c", "Indian Palace", "Dining and Drinking > Restaurant > Indian Restaurant", tel="(949) 555-0102"),
    _place("d", "Shortener Grill", "Dining and Drinking > Restaurant", tel="(949) 555-0103", website="https://bit.ly/x"),
    _place("e", "Foreign Email Grill", "Dining and Drinking > Restaurant", tel="(949) 555-0104", email="a@b.com.my"),
    _place("f", "Smile Dental", "Health and Medicine > Dentist", tel="(949) 555-0105"),
    _place("g", "Quirky Axe Throwing", "Sports and Recreation > Axe Throwing Venue", tel="(949) 555-0106"),
    _place("h", "Facebook Only Grill", "Dining and Drinking > Restaurant", website="https://www.facebook.com/x"),
]


class CategoryTests(unittest.TestCase):
    def test_known_industries(self):
        self.assertEqual(fsq.category_filter("Restaurants"), (["dining and drinking > restaurant"], None))
        self.assertEqual(fsq.category_filter("Orthodontists")[0], ["health and medicine > dentist"])
        self.assertEqual(fsq.category_filter("Chiropractors")[0], ["chiropractor"])

    def test_cuisine_qualifier(self):
        self.assertEqual(fsq.category_filter("Indian restaurants")[1], "indian")

    def test_unknown_industry_has_no_labels(self):
        self.assertEqual(fsq.category_filter("Axe throwing"), ([], None))

    def test_state_codes(self):
        self.assertEqual(fsq.state_code("California"), "CA")
        self.assertEqual(fsq.state_code("ca"), "CA")
        self.assertIsNone(fsq.state_code("Ontario"))


class CityQueryTests(unittest.TestCase):
    """The SQL, run against a fake of Foursquare's places table."""

    def setUp(self):
        self.addCleanup(get_settings.cache_clear)
        get_settings.cache_clear()
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.con.execute("ATTACH ':memory:' AS fsq")
        self.con.execute("CREATE SCHEMA fsq.datasets")
        self.con.execute(
            """CREATE TABLE fsq.datasets.places_os (fsq_place_id VARCHAR, name VARCHAR, tel VARCHAR, website VARCHAR,
               email VARCHAR, address VARCHAR, locality VARCHAR, region VARCHAR, postcode VARCHAR, country VARCHAR,
               date_closed VARCHAR, date_refreshed VARCHAR, fsq_category_labels VARCHAR[], unresolved_flags VARCHAR[])"""
        )
        insert = "INSERT INTO fsq.datasets.places_os VALUES (?, ?, ?, ?, ?, '1 Main St', ?, ?, ?, ?, ?, ?, ['Dining'], ?)"
        for row in [
            ("ok", "Good", "555", None, None, "Irvine", "CA", "92618", "US", None, "2026-09-01", None),
            ("closed", "Closed", "555", None, None, "Irvine", "CA", "92618", "US", "2025-01-01", "2026-09-01", None),
            ("flagged", "Dup", "555", None, None, "Irvine", "CA", "92618", "US", None, "2026-09-01", ["duplicate"]),
            ("stale", "Stale", "555", None, None, "Irvine", "CA", "92618", "US", None, "2019-01-01", None),
            ("nocontact", "None", None, None, None, "Irvine", "CA", "92618", "US", None, "2026-09-01", None),
            ("otherCity", "Tustin", "555", None, None, "Tustin", "CA", "92780", "US", None, "2026-09-01", None),
            ("otherState", "Irvine KY", "555", None, None, "Irvine", "KY", "40336", "US", None, "2026-09-01", None),
            ("abroad", "Irvine UK", "555", None, None, "Irvine", "CA", "92618", "GB", None, "2026-09-01", None),
        ]:
            self.con.execute(insert, list(row))

    def _ids(self, *args):
        sql, params = fsq.city_query(*args)
        return {r[0] for r in self.con.execute(sql, params).fetchall()}

    def test_keeps_only_usable_places_of_the_city(self):
        self.assertEqual(self._ids("Irvine", "CA", None), {"ok"})

    def test_stale_places_kept_when_the_age_limit_is_off(self):
        with patch.dict("os.environ", {"FOURSQUARE_MAX_AGE_DAYS": "0"}):
            get_settings.cache_clear()
            self.assertEqual(self._ids("Irvine", "CA", None), {"ok", "stale"})

    def test_zip_code(self):
        self.assertEqual(self._ids("92618", None, "92618"), {"ok"})


class SearchTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict("os.environ", {"FOURSQUARE_PLACES_TOKEN": TOKEN})
        env.start()
        self.addCleanup(env.stop)
        get_settings.cache_clear()
        self.addCleanup(get_settings.cache_clear)
        fsq._cache.clear()
        fsq._warned_no_token = False
        self.addCleanup(fsq._cache.clear)
        read = patch.object(fsq, "_read_city", return_value=ROWS)
        self.read = read.start()
        self.addCleanup(read.stop)

    def _names(self, category="Restaurants", place="Irvine, California", **kw):
        businesses, error = fsq.search_foursquare(category, place, "United States", **kw)
        self.assertIsNone(error)
        return {b["name"]: b for b in businesses}

    def test_restaurants_only_with_contact_details(self):
        self.assertEqual(
            set(self._names()),
            {"Acme Grill", "Phone Only Diner", "Indian Palace", "Shortener Grill", "Foreign Email Grill"},
        )

    def test_cleans_fields(self):
        found = self._names()
        self.assertEqual(found["Acme Grill"]["website"], "https://acme.example/")
        self.assertIsNone(found["Shortener Grill"]["website"])
        self.assertIsNone(found["Foreign Email Grill"]["email"])
        self.assertEqual(found["Acme Grill"]["address"], "1 Main St, Irvine, CA 92618")
        self.assertEqual(found["Acme Grill"]["map_url"], "https://foursquare.com/v/a")
        self.assertEqual(found["Indian Palace"]["types"], ["Indian Restaurant"])

    def test_most_contact_details_first_then_newest(self):
        businesses, _ = fsq.search_foursquare("Restaurants", "Irvine, California", "United States")
        self.assertEqual(businesses[0]["name"], "Acme Grill")
        # The same two details: the more recently refreshed one first.
        names = [b["name"] for b in businesses]
        self.assertLess(names.index("Phone Only Diner"), names.index("Indian Palace"))

    def test_cuisine_qualifier(self):
        self.assertEqual(set(self._names("Indian restaurants")), {"Indian Palace"})

    def test_dentists_and_unknown_industry(self):
        self.assertEqual(set(self._names("Dentists")), {"Smile Dental"})
        self.assertEqual(set(self._names("Axe throwing")), {"Quirky Axe Throwing"})

    def test_state_taken_from_the_region_argument(self):
        self._names(place="Irvine", region="California")
        self.assertEqual(self.read.call_args.args[1:], ("Irvine", "CA", None))

    def test_a_city_is_read_once_and_reused(self):
        self._names()
        self._names("Dentists")
        self._names("Chiropractors")
        self.assertEqual(self.read.call_count, 1)

    def test_cache_expires(self):
        with patch.dict("os.environ", {"FOURSQUARE_CACHE_SECONDS": "0"}):
            get_settings.cache_clear()
            self._names()
            self._names()
        self.assertEqual(self.read.call_count, 2)

    def test_without_a_token_does_nothing(self):
        with patch.dict("os.environ", {"FOURSQUARE_PLACES_TOKEN": ""}):
            get_settings.cache_clear()
            self.assertEqual(fsq.search_foursquare("Restaurants", "Irvine, California", "United States"), ([], None))
        self.read.assert_not_called()

    def test_not_the_us_or_not_a_city_does_nothing(self):
        self.assertEqual(fsq.search_foursquare("Restaurants", "Toronto, Ontario", "Canada"), ([], None))
        self.assertEqual(fsq.search_foursquare("Restaurants", "California", "United States"), ([], None))
        self.assertEqual(fsq.search_foursquare("Restaurants", "Irvine, Atlantis", "United States"), ([], None))
        self.read.assert_not_called()

    def test_failure_is_reported_without_the_token(self):
        self.read.side_effect = RuntimeError(f"auth failed for {TOKEN}")
        businesses, error = fsq.search_foursquare("Restaurants", "Irvine, California", "United States")
        self.assertEqual(businesses, [])
        self.assertTrue(error.startswith("Foursquare query failed"))
        self.assertNotIn(TOKEN, error)

    def test_discovery_candidates(self):
        query = discovery_v2.DiscoveryQuery("foursquare", "Restaurants", "Irvine", region="California", country="United States")
        candidates, cursor, error = discovery_v2._foursquare_fetch(query, None, 10)
        self.assertIsNone(error)
        self.assertIsNone(cursor)
        by_name = {c.name: c for c in candidates}
        acme = by_name["Acme Grill"]
        self.assertEqual((acme.provider, acme.structured, acme.phone), ("foursquare", True, "(949) 555-0100"))
        diner = by_name["Phone Only Diner"]
        self.assertEqual(diner.url, "https://foursquare.com/v/b")
        self.assertFalse(discovery_v2._is_own_site(diner.url))


if __name__ == "__main__":
    unittest.main()
