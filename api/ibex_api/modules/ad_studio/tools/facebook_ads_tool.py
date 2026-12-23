"""Meta Marketing API — paid campaign creation and management (distinct
from tools/facebook_tool.py's organic Page posting; needs the
`ads_management` permission via Meta App Review, which the organic-posting
page token usually doesn't carry, hence the separate
FACEBOOK_MARKETING_ACCESS_TOKEN setting).

Every campaign/ad set/ad this module creates is hard-coded to
status="PAUSED" — Meta's API allows creating them ACTIVE, but this app
never does that. activate_campaign() is a separate, explicit call a human
triggers after reviewing the draft; nothing here ever spends money on its
own. pause_campaign() only ever reduces spend.

Everything account-specific (ad account, page, Instagram account, WhatsApp
number, objective, destination, audience, CTA, ...) comes from the
FACEBOOK_AD_* settings in core/config.py, so switching from one business's
ad account to another is purely a .env change. Blank settings keep the
original website-traffic behavior.

Reference: https://developers.facebook.com/docs/marketing-api/reference/ad-campaign-group/"""
import json

import requests

from ibex_api.modules.ad_studio.core.config import settings

# Currencies Meta bills in whole units (no cents) — every other currency's
# budget/bid amounts are sent x100 in its minor unit (cents, paise, ...).
_ZERO_DECIMAL_CURRENCIES = {"CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"}

# CTA types that open a chat instead of a website, and the messaging app
# each one targets.
_MESSAGING_CTAS = {"WHATSAPP_MESSAGE": "WHATSAPP", "INSTAGRAM_MESSAGE": "INSTAGRAM_DIRECT", "MESSAGE_PAGE": "MESSENGER"}


class FacebookAdsError(Exception):
    pass


def _base() -> str:
    return f"https://graph.facebook.com/{settings.facebook_ads_api_version}"


def _act(path: str) -> str:
    account_id = settings.facebook_ad_account_id
    numeric_id = account_id[4:] if account_id.startswith("act_") else account_id
    return f"{_base()}/act_{numeric_id}{path}"


def _call(method: str, url: str, **kwargs) -> dict:
    kwargs.setdefault("timeout", 60)
    params = kwargs.pop("params", {}) or {}
    params["access_token"] = settings.facebook_marketing_access_token
    r = requests.request(method, url, params=params, **kwargs)
    data = r.json()
    if r.status_code != 200 or "error" in data:
        raise FacebookAdsError(f"{method} {url} failed: {data.get('error', data)}")
    return data


def _minor_units(amount: float) -> str:
    """Major currency units (e.g. 800.0 INR) -> the minor-unit integer string
    the API expects (80000 paise)."""
    factor = 1 if settings.facebook_ad_currency.upper() in _ZERO_DECIMAL_CURRENCIES else 100
    return str(int(round(amount * factor)))


def _require_config():
    if not settings.facebook_ad_account_id:
        raise FacebookAdsError("FACEBOOK_AD_ACCOUNT_ID is not configured")
    if not settings.facebook_marketing_access_token:
        raise FacebookAdsError("No Facebook marketing access token configured "
                                "(FACEBOOK_MARKETING_ACCESS_TOKEN or FACEBOOK_PAGE_TOKEN)")
    if not settings.facebook_ad_page_id:
        raise FacebookAdsError("No Facebook Page configured (FACEBOOK_AD_PAGE_ID or FACEBOOK_PAGE_ID)")
    if "WHATSAPP" in settings.facebook_ad_destination_type.upper() and not settings.facebook_ad_whatsapp_number:
        raise FacebookAdsError("FACEBOOK_AD_DESTINATION_TYPE includes WhatsApp but FACEBOOK_AD_WHATSAPP_NUMBER is blank")
    if settings.facebook_ad_budget_level not in ("campaign", "adset"):
        raise FacebookAdsError("FACEBOOK_AD_BUDGET_LEVEL must be 'campaign' or 'adset'")


def get_config_summary() -> dict:
    """Non-secret view of the active ad configuration, for the UI to show
    which account/destination a draft will be created against."""
    return {
        "configured": bool(settings.facebook_ad_account_id and settings.facebook_marketing_access_token),
        "ad_account_id": settings.facebook_ad_account_id,
        "currency": settings.facebook_ad_currency,
        "page_id": settings.facebook_ad_page_id,
        "instagram_user_id": settings.facebook_ad_instagram_user_id,
        "whatsapp_number": settings.facebook_ad_whatsapp_number,
        "objective": settings.facebook_ad_objective,
        "budget_level": settings.facebook_ad_budget_level,
        "bid_strategy": settings.facebook_ad_bid_strategy,
        "special_ad_categories": settings.facebook_ad_special_ad_categories,
        "destination_type": settings.facebook_ad_destination_type or "WEBSITE",
        "optimization_goal": settings.facebook_ad_optimization_goal,
        "cta_type": settings.facebook_ad_cta_type,
        "countries": settings.facebook_ad_countries,
        "advantage_audience": settings.facebook_ad_advantage_audience,
        "saved_audience_id": settings.facebook_ad_saved_audience_id,
    }


# ---------------------------------------------------------------------------
# Spec builders (pure — no API calls except the saved-audience lookup)
# ---------------------------------------------------------------------------

def build_targeting(countries: list = None) -> dict:
    """Audience spec from the FACEBOOK_AD_* settings. countries (from the UI)
    overrides FACEBOOK_AD_COUNTRIES. A configured saved audience replaces
    the whole spec, except for countries when the UI passes some."""
    if settings.facebook_ad_saved_audience_id:
        saved = _call("GET", f"{_base()}/{settings.facebook_ad_saved_audience_id}", params={"fields": "targeting"})
        targeting = saved.get("targeting") or {}
        if countries:
            targeting["geo_locations"] = {"countries": countries}
        return targeting

    targeting = {
        "geo_locations": {"countries": countries or settings.facebook_ad_countries},
        "age_min": settings.facebook_ad_age_min,
        "age_max": settings.facebook_ad_age_max,
    }
    if settings.facebook_ad_genders:
        targeting["genders"] = settings.facebook_ad_genders
    if settings.facebook_ad_locales:
        targeting["locales"] = settings.facebook_ad_locales
    if settings.facebook_ad_interest_ids:
        targeting["flexible_spec"] = [{"interests": [{"id": i} for i in settings.facebook_ad_interest_ids]}]
    if settings.facebook_ad_publisher_platforms:
        # Manual placements; leaving this out means Advantage+ placements.
        targeting["publisher_platforms"] = settings.facebook_ad_publisher_platforms
    targeting["targeting_automation"] = {"advantage_audience": 1 if settings.facebook_ad_advantage_audience else 0}
    return targeting


def _promoted_object() -> dict:
    promoted = {"page_id": settings.facebook_ad_page_id}
    if "WHATSAPP" in settings.facebook_ad_destination_type.upper():
        promoted["whatsapp_phone_number"] = settings.facebook_ad_whatsapp_number
    return promoted


def _bid_params() -> dict:
    params = {"bid_strategy": settings.facebook_ad_bid_strategy}
    if settings.facebook_ad_bid_amount and settings.facebook_ad_bid_strategy != "LOWEST_COST_WITHOUT_CAP":
        params["bid_amount"] = _minor_units(settings.facebook_ad_bid_amount)
    return params


def _call_to_action(link: str) -> dict:
    cta_type = settings.facebook_ad_cta_type.upper()
    if cta_type in _MESSAGING_CTAS:
        return {"type": cta_type, "value": {"app_destination": _MESSAGING_CTAS[cta_type]}}
    return {"type": cta_type, "value": {"link": link}}


# ---------------------------------------------------------------------------
# Draft creation — everything PAUSED
# ---------------------------------------------------------------------------

def upload_ad_image(image_local_path: str) -> str:
    """Uploads an image into the ad account's image library. Returns the
    image hash creatives reference (not the same as a public image URL)."""
    with open(image_local_path, "rb") as f:
        data = _call("POST", _act("/adimages"), files={"filename": f})
    images = data.get("images", {})
    if not images:
        raise FacebookAdsError(f"No image hash returned: {data}")
    return next(iter(images.values()))["hash"]


def create_campaign(name: str, daily_budget: float) -> str:
    """daily_budget is in the account currency's major unit and is only
    used here when FACEBOOK_AD_BUDGET_LEVEL=campaign (Advantage+ campaign
    budget); otherwise it goes on the ad set."""
    params = {
        "name": name,
        "objective": settings.facebook_ad_objective,
        "buying_type": settings.facebook_ad_buying_type,
        "status": "PAUSED",
        "special_ad_categories": json.dumps(settings.facebook_ad_special_ad_categories),
    }
    if settings.facebook_ad_special_ad_categories and settings.facebook_ad_special_ad_category_countries:
        params["special_ad_category_country"] = json.dumps(settings.facebook_ad_special_ad_category_countries)
    if settings.facebook_ad_budget_level == "campaign":
        params["daily_budget"] = _minor_units(daily_budget)
        params.update(_bid_params())
    data = _call("POST", _act("/campaigns"), params=params)
    return data["id"]


def create_ad_set(campaign_id: str, name: str, daily_budget: float, countries: list = None,
                   start_time: str = None, end_time: str = None) -> str:
    """start_time/end_time are ISO 8601 with a UTC offset."""
    params = {
        "name": name,
        "campaign_id": campaign_id,
        "billing_event": settings.facebook_ad_billing_event,
        "optimization_goal": settings.facebook_ad_optimization_goal,
        "targeting": json.dumps(build_targeting(countries)),
        "status": "PAUSED",
    }
    if settings.facebook_ad_budget_level == "adset":
        params["daily_budget"] = _minor_units(daily_budget)
        params.update(_bid_params())
    if settings.facebook_ad_destination_type:
        params["destination_type"] = settings.facebook_ad_destination_type
        params["promoted_object"] = json.dumps(_promoted_object())
    if start_time:
        params["start_time"] = start_time
    if end_time:
        params["end_time"] = end_time
    data = _call("POST", _act("/adsets"), params=params)
    return data["id"]


def create_ad_creative(name: str, image_hash: str, message: str, link: str,
                        headline: str = "", description: str = "") -> str:
    """link is the real destination URL — for a paid ad Meta renders an
    actual clickable CTA button (unlike an organic post). With a messaging
    CTA (FACEBOOK_AD_CTA_TYPE=WHATSAPP_MESSAGE, ...) the button opens a chat
    instead and the link is only kept as the ad's display URL."""
    link_data = {
        "image_hash": image_hash,
        "message": message,
        "link": link,
        "call_to_action": _call_to_action(link),
    }
    if headline:
        link_data["name"] = headline
    if description:
        link_data["description"] = description
    object_story_spec = {"page_id": settings.facebook_ad_page_id, "link_data": link_data}
    if settings.facebook_ad_instagram_user_id:
        object_story_spec["instagram_user_id"] = settings.facebook_ad_instagram_user_id
    data = _call("POST", _act("/adcreatives"), params={
        "name": name,
        "object_story_spec": json.dumps(object_story_spec),
    })
    return data["id"]


def create_ad(name: str, adset_id: str, creative_id: str) -> str:
    data = _call("POST", _act("/ads"), params={
        "name": name,
        "adset_id": adset_id,
        "creative": json.dumps({"creative_id": creative_id}),
        "status": "PAUSED",
    })
    return data["id"]


def create_draft_campaign(name: str, image_local_path: str, message: str, link: str,
                           daily_budget: float, countries: list = None,
                           start_time: str = None, end_time: str = None,
                           headline: str = "", description: str = "") -> dict:
    """End-to-end draft creation: image -> campaign -> ad set -> creative ->
    ad, all PAUSED. Returns the ids for every level so activate_campaign()
    can flip them on later, and so the caller can show the user exactly
    what was created before they approve spending anything."""
    _require_config()

    print("[facebook_ads] uploading image...")
    image_hash = upload_ad_image(image_local_path)

    print(f"[facebook_ads] creating campaign '{name}' ({settings.facebook_ad_objective}, PAUSED)...")
    campaign_id = create_campaign(name, daily_budget)

    print(f"[facebook_ads] creating ad set ({settings.facebook_ad_optimization_goal}, PAUSED)...")
    adset_id = create_ad_set(campaign_id, f"{name} - ad set", daily_budget, countries, start_time, end_time)

    print("[facebook_ads] creating ad creative...")
    creative_id = create_ad_creative(f"{name} - creative", image_hash, message, link, headline, description)

    print("[facebook_ads] creating ad (PAUSED)...")
    ad_id = create_ad(f"{name} - ad", adset_id, creative_id)

    print(f"[facebook_ads] draft campaign ready — campaign={campaign_id} adset={adset_id} ad={ad_id}")
    return {"campaign_id": campaign_id, "adset_id": adset_id, "creative_id": creative_id, "ad_id": ad_id,
            "currency": settings.facebook_ad_currency, "budget_level": settings.facebook_ad_budget_level}


# ---------------------------------------------------------------------------
# Management
# ---------------------------------------------------------------------------

def activate_campaign(campaign_id: str, adset_id: str, ad_id: str):
    """Flips campaign, ad set, and ad all to ACTIVE — Meta requires every
    level to be ACTIVE for an ad to actually serve, so all three are set
    here in one explicit call. This is the only function in this module
    that can cause real spend; call it only after explicit human
    confirmation."""
    print(f"[facebook_ads] ACTIVATING campaign={campaign_id} adset={adset_id} ad={ad_id} — this will start spending")
    _call("POST", f"{_base()}/{campaign_id}", params={"status": "ACTIVE"})
    _call("POST", f"{_base()}/{adset_id}", params={"status": "ACTIVE"})
    _call("POST", f"{_base()}/{ad_id}", params={"status": "ACTIVE"})
    print("[facebook_ads] campaign activated")


def pause_campaign(campaign_id: str):
    """Pausing the campaign stops delivery of everything under it."""
    print(f"[facebook_ads] pausing campaign={campaign_id}")
    _call("POST", f"{_base()}/{campaign_id}", params={"status": "PAUSED"})


def update_daily_budget(campaign_id: str, adset_id: str, daily_budget: float):
    """Sets the daily budget on whichever level holds it (per
    FACEBOOK_AD_BUDGET_LEVEL). Raising it increases spend on a live
    campaign, so callers gate it the same way as activation."""
    target = campaign_id if settings.facebook_ad_budget_level == "campaign" else adset_id
    print(f"[facebook_ads] setting daily budget {daily_budget} {settings.facebook_ad_currency} on {target}")
    _call("POST", f"{_base()}/{target}", params={"daily_budget": _minor_units(daily_budget)})


def get_campaign_status(campaign_id: str, adset_id: str, ad_id: str) -> dict:
    """Delivery/review state for each level — effective_status explains why
    something isn't serving (e.g. PENDING_REVIEW, DISAPPROVED, CAMPAIGN_PAUSED)."""
    fields = "name,status,effective_status,issues_info"
    return {
        "campaign": _call("GET", f"{_base()}/{campaign_id}", params={"fields": fields + ",daily_budget"}),
        "adset": _call("GET", f"{_base()}/{adset_id}",
                       params={"fields": fields + ",daily_budget,start_time,end_time"}),
        "ad": _call("GET", f"{_base()}/{ad_id}", params={"fields": fields + ",ad_review_feedback"}),
    }


def get_insights(object_id: str, date_preset: str = "maximum") -> dict:
    """Performance for a campaign/ad set/ad. Empty until it has delivered."""
    data = _call("GET", f"{_base()}/{object_id}/insights", params={
        "fields": "spend,impressions,reach,clicks,ctr,cpm,actions,cost_per_action_type",
        "date_preset": date_preset,
    })
    rows = data.get("data") or []
    return rows[0] if rows else {}


def get_audience_estimate(countries: list = None) -> dict:
    """Estimated audience size for the configured targeting (the "Estimated
    audience size" panel in Ads Manager). Read-only."""
    _require_config()
    data = _call("GET", _act("/delivery_estimate"), params={
        "targeting_spec": json.dumps(build_targeting(countries)),
        "optimization_goal": settings.facebook_ad_optimization_goal,
    })
    rows = data.get("data") or []
    row = rows[0] if rows else {}
    return {"lower": row.get("estimate_mau_lower_bound"), "upper": row.get("estimate_mau_upper_bound")}
