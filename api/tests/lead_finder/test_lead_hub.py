import unittest
from datetime import datetime, timezone
from unittest import mock

from ibex_api.modules.lead_finder import lead_hub
from ibex_api.modules.lead_finder.schemas import CampaignTarget, Lead, RunSummary


def _response(status_code, body):
    response = mock.Mock(status_code=status_code, text=str(body), reason="")
    response.json.return_value = body
    return response


class LeadHubHandoffTests(unittest.TestCase):
    def setUp(self):
        now = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
        self.campaign = CampaignTarget(
            campaign_id="c-1", campaign_name="Accounting, Austin",
            country="United States", state="Texas", industries=["Accounting"],
        )
        self.summary = RunSummary(
            run_id="r-1", campaign_id="c-1", campaign_name="Accounting, Austin",
            started_at=now, completed_at=now, duration_seconds=1.0,
        )
        self.lead = Lead(
            name="Northwind Accounting", business_name="Northwind Accounting LLC",
            category="Accounting", website="https://www.northwind.example/about",
            city="Austin", state="Texas", country="United States", phone="+1-555-0100",
            business_email="info@northwind.example", personal_email="priya@northwind.example",
            decision_maker_name="Priya Raman Iyer", decision_maker_role="Owner",
            source_url="https://www.yellowpages.com/austin-tx/accountants",
            google_place_id="place-1", rating=4.6, review_count=12, lead_score=80,
        )
        settings = mock.Mock(LEAD_HUB_API_URL="http://hub.example/", LEAD_HUB_TIMEOUT_SECONDS=5)
        patcher = mock.patch.object(lead_hub, "get_settings", return_value=settings)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_maps_lead_to_web_scraping_record(self):
        record = lead_hub.web_scraping_lead(self.lead, self.campaign, self.summary)

        self.assertEqual(record["lead_type"], "company")
        self.assertEqual((record["first_name"], record["last_name"]), ("Priya", "Raman Iyer"))
        self.assertEqual(record["email"], "priya@northwind.example")
        self.assertEqual(record["company_name"], "Northwind Accounting LLC")
        self.assertEqual(record["job_title"], "Owner")
        self.assertEqual(record["company"]["domain"], "northwind.example")
        self.assertEqual(record["company"]["email"], "info@northwind.example")
        self.assertEqual(record["company"]["google_place_id"], "place-1")
        # A shared directory is not a company domain, so it is not the lead source either.
        self.assertEqual(record["lead_source"], "lead-sourcing")
        self.assertEqual(record["sourcing"]["run_id"], "r-1")
        self.assertEqual(record["sourcing"]["secondary_email"], "info@northwind.example")

    def test_lead_without_decision_maker_has_no_person(self):
        lead = self.lead.model_copy(update={"decision_maker_name": None, "personal_email": None})
        record = lead_hub.web_scraping_lead(lead, self.campaign, self.summary)

        self.assertIsNone(record["first_name"])
        self.assertIsNone(record["last_name"])
        self.assertEqual(record["email"], "info@northwind.example")

    def test_posts_leads_as_one_bulk_request(self):
        with mock.patch.object(lead_hub.requests, "post",
                               return_value=_response(201, [{"lead_id": 1, "company_id": 2}])) as post:
            saved, message = lead_hub.send_to_lead_hub(self.campaign, [self.lead], self.summary)

        self.assertTrue(saved)
        self.assertEqual(message, "Sent 1 leads to the Lead Hub.")
        url = post.call_args.args[0]
        self.assertEqual(url, "http://hub.example/webScrapingLeads")
        self.assertIsInstance(post.call_args.kwargs["json"], list)

    def test_rejection_raises_with_hub_detail(self):
        with mock.patch.object(lead_hub.requests, "post",
                               return_value=_response(422, {"detail": "[0]: bad"})):
            with self.assertRaisesRegex(RuntimeError, r"HTTP 422: \[0\]: bad"):
                lead_hub.send_to_lead_hub(self.campaign, [self.lead], self.summary)

    def test_not_configured_or_empty_sends_nothing(self):
        with mock.patch.object(lead_hub.requests, "post") as post:
            self.assertTrue(lead_hub.send_to_lead_hub(self.campaign, [], self.summary)[0])
            lead_hub.get_settings.return_value.LEAD_HUB_API_URL = None
            self.assertFalse(lead_hub.send_to_lead_hub(self.campaign, [self.lead], self.summary)[0])
        post.assert_not_called()


class ExportEndpointTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        from ibex_api.modules.lead_finder.backend import main

        self.main = main
        self.client = TestClient(main.app)
        self.body = {
            "campaign": {"campaign_id": "c-1", "campaign_name": "Accounting, Austin", "state": "Texas"},
            "run_summary": {
                "run_id": "r-1", "campaign_id": "c-1", "campaign_name": "Accounting, Austin",
                "started_at": "2026-10-03T12:00:00Z", "completed_at": "2026-10-03T12:01:00Z",
                "duration_seconds": 60,
            },
            "leads": [{"name": "Northwind Accounting", "business_email": "info@northwind.example"}],
        }

    def post(self, **patches):
        with mock.patch.object(self.main, "lead_hub_configured", return_value=patches.get("configured", True)), \
                mock.patch.object(self.main, "send_to_lead_hub", side_effect=patches.get("error"),
                                  return_value=(True, "Sent 1 leads to the Lead Hub.")) as send:
            return self.client.post("/export-to-lead-hub", json=self.body), send

    def test_sends_reviewed_leads(self):
        response, send = self.post()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"sent": 1, "message": "Sent 1 leads to the Lead Hub."})
        campaign, leads, summary = send.call_args.args
        self.assertEqual((campaign.campaign_id, leads[0].name, summary.run_id),
                         ("c-1", "Northwind Accounting", "r-1"))

    def test_not_configured_is_503(self):
        response, send = self.post(configured=False)
        self.assertEqual(response.status_code, 503)
        send.assert_not_called()

    def test_hub_rejection_is_502(self):
        response, _ = self.post(error=RuntimeError("Lead Hub rejected leads 1-1: HTTP 422: bad"))
        self.assertEqual(response.status_code, 502)
        self.assertIn("HTTP 422: bad", response.json()["detail"])

    def test_no_leads_is_422(self):
        self.body["leads"] = []
        response, send = self.post()
        self.assertEqual(response.status_code, 422)
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
