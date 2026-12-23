import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from ibex_api.modules.lead_finder.config.settings import get_settings
from ibex_api.modules.lead_finder.usage import RunUsage, count_call, submit_in_context, track_usage


class RunUsageTests(unittest.TestCase):
    def test_estimates_cost_from_tokens_and_api_calls(self):
        usage = RunUsage()
        usage.add_tokens("gpt-4o-mini", SimpleNamespace(input_tokens=1_000_000, output_tokens=100_000, cache_read_tokens=0))
        settings = get_settings()
        # Tavily/Brave are free within their allowance; price them as if exceeded.
        with patch.object(settings, "TAVILY_COST_PER_SEARCH", 0.008),                 patch.object(settings, "BRAVE_COST_PER_SEARCH", 0.005), track_usage(usage):
            count_call("tavily_searches", 10)
            count_call("brave_searches", 5)
            count_call("free_searches", 40)  # free: no cost
            snap = usage.snapshot()

        self.assertEqual(snap["total_tokens"], 1_100_000)
        self.assertAlmostEqual(snap["llm_cost_usd"], 0.15 + 0.06)
        self.assertAlmostEqual(snap["api_cost_usd"], 10 * 0.008 + 5 * 0.005)
        self.assertTrue(snap["llm_priced"])

    def test_unknown_model_reports_tokens_without_llm_cost(self):
        usage = RunUsage()
        usage.add_tokens("some-new-model", SimpleNamespace(input_tokens=500, output_tokens=50, cache_read_tokens=0))
        snap = usage.snapshot()
        self.assertEqual(snap["total_tokens"], 550)
        self.assertEqual(snap["llm_cost_usd"], 0)
        self.assertFalse(snap["llm_priced"])

    def test_calls_in_worker_threads_count_against_the_run(self):
        usage = RunUsage()
        with track_usage(usage), ThreadPoolExecutor(max_workers=4) as pool:
            for future in [submit_in_context(pool, count_call, "places_text_searches") for _ in range(8)]:
                future.result()
        self.assertEqual(usage.calls["places_text_searches"], 8)

    def test_calls_outside_a_run_are_ignored(self):
        count_call("places_text_searches")  # no tracker: must not raise


if __name__ == "__main__":
    unittest.main()
