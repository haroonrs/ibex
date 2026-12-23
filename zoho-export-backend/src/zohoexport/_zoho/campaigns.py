"""Campaign Management API.

Docs: https://www.zoho.com/campaigns/help/developers/campaign-management.html

Each method maps 1:1 to a documented endpoint. Scopes listed in docstrings are
the minimum; ``ZohoCampaigns.campaign.ALL`` covers everything here.
"""

from __future__ import annotations

from typing import Any

from .http import ZohoHTTP
from .models import (
    CampaignDetails,
    CampaignStatusFilter,
    CampaignSummary,
    CampaignType,
    CloneCampaignResult,
    CouponDetails,
    CreateCampaignResult,
    RecipientAction,
    RecipientRecord,
    SendCampaignResult,
    SentCampaignSummary,
    SimpleResult,
    SortOrder,
    parse_loose,
)


class CampaignsAPI:
    def __init__(self, http: ZohoHTTP, *, default_topic_id: str | None = None) -> None:
        self._http = http
        self._default_topic_id = default_topic_id

    # -- read ---------------------------------------------------------------

    def recent(
        self,
        *,
        status: CampaignStatusFilter | str = CampaignStatusFilter.ALL,
        sort: SortOrder | str = SortOrder.DESC,
        from_index: int = 1,
        range_: int = 20,
    ) -> list[CampaignSummary]:
        """``recentcampaigns`` - page through campaigns, optionally by status. Scope: campaign.READ."""
        payload = self._http.get(
            "recentcampaigns",
            {"status": status, "sort": sort, "fromindex": from_index, "range": range_},
        )
        return [CampaignSummary.model_validate(c) for c in parse_loose(payload.get("recent_campaigns")) or []]

    def recent_sent(self, *, limit: int = 20) -> list[SentCampaignSummary]:
        """``recentsentcampaigns`` - most recently *sent* campaigns. Scope: campaign.READ."""
        payload = self._http.get("recentsentcampaigns", {"limit": limit, "version": "1.1"})
        return [SentCampaignSummary.model_validate(c) for c in parse_loose(payload.get("recent_sent_campaigns")) or []]

    def details(self, campaign_key: str, *, campaign_type: CampaignType | str = CampaignType.NORMAL) -> CampaignDetails:
        """``getcampaigndetails`` - status, sender info, lists and report metrics. Scope: campaign.READ."""
        payload = self._http.get("getcampaigndetails", {"campaignkey": campaign_key, "campaigntype": campaign_type})
        return CampaignDetails.model_validate(payload)

    def report(self, campaign_key: str) -> CampaignDetails:
        """``campaignreports`` - report summary for one campaign. Scope: campaign.READ."""
        payload = self._http.get("campaignreports", {"campaignkey": campaign_key})
        return CampaignDetails.model_validate(payload)

    def last_report(self) -> CampaignDetails:
        """``getlastcampaignreport`` - report of the most recently sent campaign. Scope: campaign.READ."""
        payload = self._http.post("getlastcampaignreport")
        return CampaignDetails.model_validate(payload)

    def recipients(
        self,
        campaign_key: str,
        action: RecipientAction | str,
        *,
        from_index: int | None = None,
        range_: int | None = None,
    ) -> list[RecipientRecord]:
        """``getcampaignrecipientsdata`` - contacts by outcome (sent/opened/clicked/...). Scope: campaign.READ.

        Only works after the campaign has been sent (error 6002 otherwise).
        """
        payload = self._http.post(
            "getcampaignrecipientsdata",
            {"campaignkey": campaign_key, "action": action, "fromindex": from_index, "range": range_},
        )
        return [RecipientRecord.model_validate(r) for r in parse_loose(payload.get("list_of_details")) or []]

    # -- write --------------------------------------------------------------

    def create(
        self,
        *,
        campaign_name: str,
        subject: str,
        from_email: str,
        from_name: str | None = None,
        list_keys: list[str] | None = None,
        segment_ids: list[str | int] | None = None,
        content_url: str | None = None,
        topic_id: str | None = None,
    ) -> CreateCampaignResult:
        """``createCampaign`` - create a draft campaign. Scope: campaign.CREATE.

        Recipients come from ``list_keys`` (mailing lists) and/or ``segment_ids``;
        if both are given Zoho uses the lists. ``content_url`` must be a public
        HTML URL; without it the campaign has no content and cannot be sent.
        ``topic_id`` is mandatory for orgs on topic management (falls back to
        ``ZOHO_DEFAULT_TOPIC_ID``).
        """
        if not list_keys and not segment_ids:
            raise ValueError("create() needs at least one of list_keys or segment_ids")
        params: dict[str, Any] = {
            "campaignname": campaign_name,
            "subject": subject,
            "from_email": from_email,
            "from_name": from_name,
            "content_url": content_url,
            "topicId": topic_id or self._default_topic_id,
        }
        if list_keys:
            # Documented shape: {"<listkey>": [], ...} - the inner arrays are segment ids, unused here.
            params["list_details"] = {key: [] for key in list_keys}
        if segment_ids:
            params["segments"] = list(segment_ids)
        return CreateCampaignResult.model_validate(self._http.post("createCampaign", params))

    def send(self, campaign_key: str) -> SendCampaignResult:
        """``sendcampaign`` - send immediately. Scope: campaign.UPDATE."""
        return SendCampaignResult.model_validate(self._http.post("sendcampaign", {"campaignkey": campaign_key}))

    def schedule(
        self,
        campaign_key: str,
        *,
        date: str,
        hour: int,
        minute: int,
        am_pm: str,
        sending_tz: str | None = None,
        time_warp: bool | None = None,
    ) -> SendCampaignResult:
        """``sendcampaign?isschedule=true`` - schedule for later. Scope: campaign.UPDATE.

        ``date`` is ``mm/dd/yyyy``; ``hour`` 1-12; ``minute`` 0-55 in steps of 5;
        ``am_pm`` "AM"/"PM"; ``sending_tz`` an IANA zone such as ``America/New_York``.
        """
        if not 1 <= hour <= 12:
            raise ValueError("hour must be 1-12")
        if minute % 5 or not 0 <= minute <= 55:
            raise ValueError("minute must be 0-55 in steps of 5")
        payload = self._http.post(
            "sendcampaign",
            {
                "isschedule": "true",
                "campaignkey": campaign_key,
                "scheduledate": date,
                "schedulehour": hour,
                "scheduleminute": f"{minute:02d}",
                "am_pm": am_pm.upper(),
                "sendingTZ": sending_tz,
                "istimewarp": time_warp,
            },
        )
        return SendCampaignResult.model_validate(payload)

    def clone(
        self,
        old_campaign_key: str,
        *,
        campaign_name: str,
        subject: str,
        from_name: str | None = None,
        from_email: str | None = None,
        reply_to: str | None = None,
    ) -> CloneCampaignResult:
        """``json/clonecampaign`` - copy an existing campaign into a new draft. Scope: campaign.CREATE."""
        info: dict[str, Any] = {
            "campaignname": campaign_name,
            "subject": subject,
            "oldcampaignkey": old_campaign_key,
            "encode_type": "UTF-8",
        }
        if from_name:
            info["from_name"] = from_name
        if from_email:
            info["from_add"] = from_email
        if reply_to:
            info["reply_to"] = reply_to
        return CloneCampaignResult.model_validate(self._http.post("json/clonecampaign", {"campaigninfo": info}))

    def delete(self, campaign_key: str) -> SimpleResult:
        """``deletecampaign``. Scope: campaign.DELETE."""
        return SimpleResult.model_validate(self._http.get("deletecampaign", {"campaignkey": campaign_key}))

    # -- coupons ------------------------------------------------------------

    def coupon_details(self, coupon_code: str) -> CouponDetails:
        """``coupon/coupondetails``. Scope: campaign.READ. Quota: 100 calls / 10 min."""
        payload = self._http.post("coupon/coupondetails", {"couponCode": coupon_code}, fmt_param="type")
        return CouponDetails.model_validate(payload.get("CouponDetails") or payload)

    def mark_coupon_used(self, coupon_code: str) -> SimpleResult:
        """``coupon/changestatus`` with ``changeStatus=used``. Scope: campaign.UPDATE."""
        payload = self._http.get(
            "coupon/changestatus", {"couponCode": coupon_code, "changeStatus": "used"}, fmt_param="type"
        )
        return SimpleResult.model_validate(payload)
