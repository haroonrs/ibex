import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from usage import RunUsage, count_call, submit_in_context, track_usage


class RunUsageTests(unittest.TestCase):
    def test_estimates_cost_from_tokens_and_api_calls(self):
        usage = RunUsage()
        usage.add_tokens("gpt-4o-mini", SimpleNamespace(input_tokens=1_000_000, output_tokens=100_000, cache_read_tokens=0))
        with track_usage(usage):
            count_call("serpapi_searches", 10)
            count_call("places_details", 5)

        snap = usage.snapshot()
        self.assertEqual(snap["total_tokens"], 1_100_000)
        self.assertAlmostEqual(snap["llm_cost_usd"], 0.15 + 0.06)
        self.assertAlmostEqual(snap["api_cost_usd"], 10 * 0.015 + 5 * 0.020)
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
            for future in [submit_in_context(pool, count_call, "serpapi_searches") for _ in range(8)]:
                future.result()
        self.assertEqual(usage.calls["serpapi_searches"], 8)

    def test_calls_outside_a_run_are_ignored(self):
        count_call("serpapi_searches")  # no tracker: must not raise


if __name__ == "__main__":
    unittest.main()
