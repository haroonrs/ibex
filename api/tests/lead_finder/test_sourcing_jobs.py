import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from fastapi.testclient import TestClient

from ibex_api.modules.lead_finder.backend import main
from ibex_api.modules.lead_finder.schemas import DiscoveryMetrics, Lead, RunSummary

CAMPAIGN = {"campaign": {"campaign_id": "c-1", "state": "California", "industries": ["Restaurants"]}, "lead_count": 2}


def fake_run(campaign, source_count, lead_count, options, progress=None, usage=None, should_stop=None):
    progress({"stage": "discovering", "queries_executed": 1, "queries_planned": 1})
    leads = [Lead(name="Alpha Cafe", phone="555-0100")]
    progress({"stage": "enriching", "batches_done": 1, "batches_total": 1, "leads_found": 1, "leads": leads})
    now = datetime.now(timezone.utc)
    metrics = DiscoveryMetrics(requested_sources=source_count, requested_leads=lead_count, raw_candidate_target=1)
    summary = RunSummary(
        run_id="r-1", campaign_id="c-1", campaign_name="", started_at=now, completed_at=now,
        duration_seconds=0.1, leads_returned=1, usage=usage.snapshot(),
    )
    return [], leads, summary, metrics


class SourcingJobTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def wait_for(self, job_id):
        for _ in range(100):
            body = self.client.get(f"/v2/sourcing-jobs/{job_id}").json()
            if body["status"] != "running":
                return body
            time.sleep(0.02)
        self.fail("job did not finish")

    @mock.patch.object(main, "run_sourcing_campaign_v2", side_effect=fake_run)
    def test_job_reports_progress_and_result(self, _run):
        response = self.client.post("/v2/sourcing-jobs", json={**CAMPAIGN, "persist_to_database": False})
        self.assertEqual(response.status_code, 202)

        body = self.wait_for(response.json()["job_id"])

        self.assertEqual(body["status"], "succeeded")
        self.assertEqual(body["stage"], "done")
        self.assertEqual(body["progress"]["leads_found"], 1)
        self.assertEqual(body["result"]["leads"][0]["name"], "Alpha Cafe")
        self.assertIn("total_cost_usd", body["result"]["run_summary"]["usage"])

    def test_stopped_job_returns_the_leads_found_so_far(self):
        def slow_run(campaign, source_count, lead_count, options, progress=None, usage=None, should_stop=None):
            for _ in range(200):
                if should_stop():
                    break
                time.sleep(0.01)
            return fake_run(campaign, source_count, lead_count, options, progress, usage)

        with mock.patch.object(main, "run_sourcing_campaign_v2", side_effect=slow_run):
            job_id = self.client.post("/v2/sourcing-jobs", json={**CAMPAIGN, "persist_to_database": False}).json()["job_id"]
            cancel = self.client.post(f"/v2/sourcing-jobs/{job_id}/cancel")
            body = self.wait_for(job_id)

        self.assertEqual(cancel.status_code, 202)
        self.assertEqual(body["status"], "cancelled")
        self.assertTrue(body["stop_requested"])
        self.assertEqual(body["result"]["leads"][0]["name"], "Alpha Cafe")

    def test_cancel_unknown_job_is_404(self):
        self.assertEqual(self.client.post("/v2/sourcing-jobs/nope/cancel").status_code, 404)

    @mock.patch.object(main, "run_sourcing_campaign_v2", side_effect=RuntimeError("Search quota exceeded"))
    def test_failed_job_reports_the_error(self, _run):
        job_id = self.client.post("/v2/sourcing-jobs", json={**CAMPAIGN, "persist_to_database": False}).json()["job_id"]

        body = self.wait_for(job_id)

        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["error"], "Search quota exceeded")

    def test_invalid_campaign_is_rejected_before_starting(self):
        response = self.client.post("/v2/sourcing-jobs", json={"campaign": {"state": "California"}})
        self.assertEqual(response.status_code, 400)

    def test_unknown_job_is_404(self):
        self.assertEqual(self.client.get("/v2/sourcing-jobs/nope").status_code, 404)


if __name__ == "__main__":
    unittest.main()
