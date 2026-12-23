import unittest
from unittest import mock

import requests

from ibex_api.modules.lead_finder.tools import google_places
from ibex_api.modules.lead_finder.usage import RunUsage, track_usage

KEY = "test-key-123"


def settings(key=KEY, cap=100):
    return mock.Mock(GOOGLE_PLACES_API_KEY=key, GOOGLE_PLACES_MAX_REQUESTS_PER_RUN=cap, SEARCH_TIMEOUT_SECONDS=5)


def response(status=200, body=None, reason=""):
    r = mock.Mock(status_code=status, reason=reason)
    r.json.return_value = body if body is not None else {}
    return r


PLACE = {
    "id": "ChIJ-abc",
    "displayName": {"text": "Alpha Dental"},
    "formattedAddress": "100 Main St, McKinney, TX 75069, USA",
    "nationalPhoneNumber": "(972) 555-0100",
    "websiteUri": "https://alphadental.example/",
    "rating": 4.8,
    "userRatingCount": 132,
    "googleMapsUri": "https://maps.google.com/?cid=1",
    "businessStatus": "OPERATIONAL",
    "types": ["dentist", "health"],
}


class GooglePlacesTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(google_places, "get_settings", return_value=settings())
        self.get_settings = patcher.start()
        self.addCleanup(patcher.stop)

    @mock.patch.object(google_places.requests, "post")
    def test_parses_places_and_next_page_token(self, post):
        post.return_value = response(body={"places": [PLACE, {"id": "no-name"}], "nextPageToken": "page-2"})

        businesses, token, error = google_places.search_google_places("dentist in McKinney, Texas")

        self.assertIsNone(error)
        self.assertEqual(token, "page-2")
        self.assertEqual(len(businesses), 1)  # a place without a name is dropped
        self.assertEqual(businesses[0], {
            "name": "Alpha Dental",
            "address": "100 Main St, McKinney, TX 75069, USA",
            "phone": "(972) 555-0100",
            "website": "https://alphadental.example/",
            "rating": 4.8,
            "review_count": 132,
            "place_id": "ChIJ-abc",
            "maps_url": "https://maps.google.com/?cid=1",
            "business_status": "OPERATIONAL",
            "types": ["dentist", "health"],
        })

    @mock.patch.object(google_places.requests, "post")
    def test_request_shape_key_in_header_and_field_mask(self, post):
        post.return_value = response(body={"places": []})

        google_places.search_google_places("dentist in McKinney, Texas")

        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://places.googleapis.com/v1/places:searchText")
        self.assertEqual(kwargs["headers"]["X-Goog-Api-Key"], KEY)
        mask = kwargs["headers"]["X-Goog-FieldMask"].split(",")
        for field in ("places.websiteUri", "places.nationalPhoneNumber", "places.id", "nextPageToken"):
            self.assertIn(field, mask)
        for field in ("places.rating", "places.userRatingCount"):  # same tier as phone and website
            self.assertIn(field, mask)
        self.assertNotIn("places.reviews", mask)  # review texts are a costlier tier
        self.assertEqual(kwargs["json"], {"textQuery": "dentist in McKinney, Texas", "pageSize": 20, "languageCode": "en"})
        self.assertNotIn(KEY, args[0])

    @mock.patch.object(google_places.requests, "post")
    def test_rectangle_and_page_token_are_sent(self, post):
        post.return_value = response(body={"places": []})

        google_places.search_google_places("dentist", rectangle=(33.1, -96.7, 33.3, -96.5), page_token="tok")

        body = post.call_args.kwargs["json"]
        self.assertEqual(body["locationRestriction"]["rectangle"],
                         {"low": {"latitude": 33.1, "longitude": -96.7}, "high": {"latitude": 33.3, "longitude": -96.5}})
        self.assertEqual(body["pageToken"], "tok")

    @mock.patch.object(google_places.requests, "post")
    def test_missing_key_makes_no_request(self, post):
        self.get_settings.return_value = settings(key=None)

        businesses, token, error = google_places.search_google_places("dentist")

        self.assertEqual((businesses, token), ([], None))
        self.assertIn("GOOGLE_PLACES_API_KEY", error)
        post.assert_not_called()

    @mock.patch.object(google_places.requests, "post")
    def test_google_error_is_returned_with_its_message_and_never_the_key(self, post):
        post.return_value = response(403, {"error": {"message": "Places API (New) has not been used in project 1 before or it is disabled."}}, "Forbidden")

        businesses, token, error = google_places.search_google_places("dentist")

        self.assertEqual((businesses, token), ([], None))
        self.assertIn("HTTP 403", error)
        self.assertIn("has not been used", error)
        self.assertNotIn(KEY, error)

    @mock.patch.object(google_places.requests, "post", side_effect=requests.ConnectTimeout("timed out"))
    def test_network_failure_is_an_error_not_an_exception(self, _post):
        businesses, token, error = google_places.search_google_places("dentist")

        self.assertEqual((businesses, token), ([], None))
        self.assertIn("ConnectTimeout", error)

    @mock.patch.object(google_places.requests, "post")
    def test_each_request_is_counted_and_priced_in_the_run_usage(self, post):
        post.return_value = response(body={"places": []})
        usage = RunUsage()

        with track_usage(usage), mock.patch("ibex_api.modules.lead_finder.usage.get_settings", return_value=mock.Mock(
                LLM_PRICES_PER_MILLION={}, GOOGLE_PLACES_COST_PER_REQUEST=0.035,
                TAVILY_COST_PER_SEARCH=0.0, BRAVE_COST_PER_SEARCH=0.0)):
            for _ in range(3):
                google_places.search_google_places("dentist")
            snapshot = usage.snapshot()

        self.assertEqual(snapshot["google_places_requests"], 3)
        self.assertEqual(snapshot["api_cost_usd"], 0.105)

    @mock.patch.object(google_places.requests, "post")
    def test_spending_cap_stops_requests_without_calling_google(self, post):
        self.get_settings.return_value = settings(cap=2)
        post.return_value = response(body={"places": []})
        usage = RunUsage()

        with track_usage(usage):
            results = [google_places.search_google_places("dentist") for _ in range(4)]

        self.assertEqual(post.call_count, 2)
        self.assertEqual([r[2] is None for r in results], [True, True, False, False])
        self.assertIn("limit reached (2 per run)", results[2][2])
        self.assertEqual(usage.calls["google_places_requests"], 2)

    @mock.patch.object(google_places.requests, "post")
    def test_a_run_can_lower_the_limit_but_never_raise_it(self, post):
        post.return_value = response(body={"places": []})

        lower = RunUsage()
        lower.limits["google_places_requests"] = 3  # the run asked for 3; the server allows 100
        with track_usage(lower):
            results = [google_places.search_google_places("dentist") for _ in range(5)]
        self.assertEqual([r[2] is None for r in results], [True, True, True, False, False])
        self.assertIn("(3 per run)", results[3][2])

        post.reset_mock()
        self.get_settings.return_value = settings(cap=2)  # the server allows 2; the run asked for 50
        higher = RunUsage()
        higher.limits["google_places_requests"] = 50
        with track_usage(higher):
            results = [google_places.search_google_places("dentist") for _ in range(4)]
        self.assertEqual(post.call_count, 2)
        self.assertIn("(2 per run)", results[2][2])

    @mock.patch.object(google_places.time, "sleep")
    @mock.patch.object(google_places.requests, "post")
    def test_a_temporary_google_error_is_retried_and_counted_once(self, post, sleep):
        post.side_effect = [response(503, {"error": {"message": "The service is currently unavailable."}}),
                            response(503, {"error": {"message": "The service is currently unavailable."}}),
                            response(body={"places": [PLACE]})]
        usage = RunUsage()

        with track_usage(usage):
            businesses, token, error = google_places.search_google_places("dentist")

        self.assertIsNone(error)
        self.assertEqual(len(businesses), 1)
        self.assertEqual(post.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1.0, 2.0])
        self.assertEqual(usage.calls["google_places_requests"], 1)  # one successful request, billed once

    @mock.patch.object(google_places.time, "sleep")
    @mock.patch.object(google_places.requests, "post")
    def test_giving_up_after_the_retries_reports_the_error_and_is_not_counted(self, post, sleep):
        post.return_value = response(503, {"error": {"message": "The service is currently unavailable."}})
        usage = RunUsage()

        with track_usage(usage):
            businesses, token, error = google_places.search_google_places("dentist")

        self.assertEqual((businesses, token), ([], None))
        self.assertIn("HTTP 503", error)
        self.assertEqual(post.call_count, 3)  # the first try and two retries
        self.assertEqual(usage.calls["google_places_requests"], 0)  # failed requests are not billed

    @mock.patch.object(google_places.time, "sleep")
    @mock.patch.object(google_places.requests, "post")
    def test_a_rejected_request_is_not_retried_or_counted(self, post, sleep):
        post.return_value = response(403, {"error": {"message": "billing is not enabled"}})
        usage = RunUsage()

        with track_usage(usage):
            _, _, error = google_places.search_google_places("dentist")

        self.assertIn("HTTP 403", error)
        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(usage.calls["google_places_requests"], 0)

    @mock.patch.object(google_places.requests, "post", side_effect=requests.ReadTimeout("slow"))
    def test_a_request_with_no_answer_stays_counted_because_it_may_have_been_billed(self, _post):
        usage = RunUsage()

        with track_usage(usage):
            _, _, error = google_places.search_google_places("dentist")

        self.assertIn("ReadTimeout", error)
        self.assertEqual(usage.calls["google_places_requests"], 1)

    def test_reserve_is_atomic_under_parallel_workers(self):
        from concurrent.futures import ThreadPoolExecutor

        usage = RunUsage()
        with ThreadPoolExecutor(max_workers=16) as pool:
            granted = list(pool.map(lambda _: usage.reserve("google_places_requests", 10), range(200)))

        self.assertEqual(sum(granted), 10)
        self.assertEqual(usage.calls["google_places_requests"], 10)


if __name__ == "__main__":
    unittest.main()
