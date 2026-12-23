import sys
import types
import unittest
from unittest.mock import patch

from ibex_api.modules.lead_finder.tools.scraping.scrapling_engine import ScraplingEngine


class RuntimeDependencyTests(unittest.TestCase):
    def test_scrapling_engine_uses_lightweight_static_fetcher(self):
        calls = []

        class FakeFetcher:
            @staticmethod
            def get(url, **kwargs):
                calls.append((url, kwargs))
                return types.SimpleNamespace(
                    html_content="<html><body>Useful content</body></html>",
                    status=200,
                )

        fake_fetchers = types.ModuleType("scrapling.fetchers")
        fake_fetchers.Fetcher = FakeFetcher
        with patch.dict(sys.modules, {"scrapling.fetchers": fake_fetchers}):
            result = ScraplingEngine().fetch("https://example.test")

        self.assertTrue(result.success)
        self.assertEqual(result.engine, "scrapling")
        self.assertEqual(calls[0][0], "https://example.test")
        self.assertEqual(calls[0][1]["impersonate"], "chrome")
        self.assertEqual(calls[0][1]["retries"], 1)



if __name__ == "__main__":
    unittest.main()
