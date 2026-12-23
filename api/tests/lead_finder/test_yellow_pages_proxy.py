"""The optional Yellow Pages proxy: used only when configured, retried on a
block, and never written to an error message."""

import sys
import types
import unittest
from unittest.mock import MagicMock, patch

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.tools import yellow_pages

PAGE = """
<div class="search-results organic">
  <div class="result" data-ypid="1">
    <a class="business-name" href="/irvine-ca/mip/acme-1">Acme Grill</a>
    <div class="phones">(949) 555-0100</div>
    <a class="track-visit-website" href="https://acme.example">Website</a>
  </div>
</div>
"""
PROXY = "http://user:s3cret@proxy.example:8000"


def _response(status, text=""):
    response = MagicMock()
    response.status_code = status
    response.text = text
    return response


class YellowPagesProxyTests(unittest.TestCase):
    def setUp(self):
        self.get = MagicMock()
        fake = types.ModuleType("curl_cffi")
        fake.requests = types.SimpleNamespace(get=self.get)
        patcher = patch.dict(sys.modules, {"curl_cffi": fake})
        patcher.start()
        self.addCleanup(patcher.stop)
        get_settings.cache_clear()
        self.addCleanup(get_settings.cache_clear)

    def _settings(self, **env):
        patcher = patch.dict("os.environ", env)
        patcher.start()
        self.addCleanup(patcher.stop)
        get_settings.cache_clear()

    def test_no_proxy_connects_directly(self):
        self._settings(YELLOW_PAGES_PROXY_URL="")
        self.get.return_value = _response(200, PAGE)
        businesses, error = yellow_pages.search_yellow_pages("Restaurants", "Irvine, California")
        self.assertIsNone(error)
        self.assertEqual([b["name"] for b in businesses], ["Acme Grill"])
        self.assertIsNone(self.get.call_args.kwargs["proxies"])
        self.assertEqual(self.get.call_count, 1)

    def test_proxy_is_used_when_set(self):
        self._settings(YELLOW_PAGES_PROXY_URL=PROXY)
        self.get.return_value = _response(200, PAGE)
        businesses, error = yellow_pages.search_yellow_pages("Restaurants", "Irvine, California")
        self.assertIsNone(error)
        self.assertEqual(len(businesses), 1)
        self.assertEqual(self.get.call_args.kwargs["proxies"], {"http": PROXY, "https": PROXY})

    def test_blocked_try_is_repeated_through_the_proxy(self):
        self._settings(YELLOW_PAGES_PROXY_URL=PROXY, YELLOW_PAGES_PROXY_ATTEMPTS="3")
        self.get.side_effect = [_response(403), _response(403), _response(200, PAGE)]
        businesses, error = yellow_pages.search_yellow_pages("Restaurants", "Irvine, California")
        self.assertIsNone(error)
        self.assertEqual(len(businesses), 1)
        self.assertEqual(self.get.call_count, 3)

    def test_gives_up_after_the_configured_attempts(self):
        self._settings(YELLOW_PAGES_PROXY_URL=PROXY, YELLOW_PAGES_PROXY_ATTEMPTS="2")
        self.get.return_value = _response(403)
        businesses, error = yellow_pages.search_yellow_pages("Restaurants", "Irvine, California")
        self.assertEqual(businesses, [])
        self.assertEqual(error, "Yellow Pages returned HTTP 403 via proxy")
        self.assertEqual(self.get.call_count, 2)

    def test_direct_403_is_not_retried(self):
        self._settings(YELLOW_PAGES_PROXY_URL="")
        self.get.return_value = _response(403)
        _, error = yellow_pages.search_yellow_pages("Restaurants", "Irvine, California")
        self.assertEqual(error, "Yellow Pages returned HTTP 403")
        self.assertEqual(self.get.call_count, 1)

    def test_proxy_credentials_never_appear_in_the_error(self):
        self._settings(YELLOW_PAGES_PROXY_URL=PROXY, YELLOW_PAGES_PROXY_ATTEMPTS="2")
        self.get.side_effect = RuntimeError(f"cannot connect to {PROXY}")
        businesses, error = yellow_pages.search_yellow_pages("Restaurants", "Irvine, California")
        self.assertEqual(businesses, [])
        self.assertNotIn("s3cret", error)
        self.assertNotIn("user:", error)
        self.assertIn("<proxy>", error)

    def test_bad_proxy_login_is_reported_plainly(self):
        self._settings(YELLOW_PAGES_PROXY_URL=PROXY, YELLOW_PAGES_PROXY_ATTEMPTS="1")
        self.get.return_value = _response(407)
        _, error = yellow_pages.search_yellow_pages("Restaurants", "Irvine, California")
        self.assertIn("rejected the credentials", error)

    def test_past_the_last_page_is_not_an_error(self):
        self._settings(YELLOW_PAGES_PROXY_URL=PROXY)
        self.get.return_value = _response(404)
        self.assertEqual(yellow_pages.search_yellow_pages("Restaurants", "Irvine, California", page=9), ([], None))


if __name__ == "__main__":
    unittest.main()
