"""Facebook agent — writes Facebook-specific ad copy and, once an image
exists, can post it to the connected Facebook Page via
tools/facebook_tool.py, or create/manage a paid ad campaign via
tools/facebook_ads_tool.py (a separate Meta Marketing API integration,
distinct from organic posting — see that module's docstring for why
campaigns are always created PAUSED)."""
from ibex_api.modules.ad_studio.agents._common import generate_platform_copy
from ibex_api.modules.ad_studio.tools import facebook_ads_tool
from ibex_api.modules.ad_studio.tools.facebook_tool import post_to_facebook as _post_to_facebook


def write_copy(**brief) -> str:
    return generate_platform_copy("ad_copy_facebook", complexity="high", **brief)


def post(image_local_path: str, caption: str) -> str:
    return _post_to_facebook(image_local_path, caption)


def ad_config() -> dict:
    return facebook_ads_tool.get_config_summary()


def create_ad_campaign(name: str, image_local_path: str, message: str, link: str,
                        daily_budget: float, countries: list = None,
                        start_time: str = None, end_time: str = None,
                        headline: str = "", description: str = "") -> dict:
    """Creates a draft (PAUSED) Meta ad campaign/ad set/ad. Returns the ids
    needed to activate it later — nothing here spends money. daily_budget is
    in the ad account's currency (FACEBOOK_AD_CURRENCY)."""
    return facebook_ads_tool.create_draft_campaign(name, image_local_path, message, link, daily_budget, countries,
                                                    start_time, end_time, headline, description)


def activate_ad_campaign(campaign_id: str, adset_id: str, ad_id: str):
    """Flips a previously-created draft campaign to ACTIVE — this is the
    one call in the whole ads flow that spends real money. Only call it
    after explicit human confirmation."""
    facebook_ads_tool.activate_campaign(campaign_id, adset_id, ad_id)


def pause_ad_campaign(campaign_id: str):
    facebook_ads_tool.pause_campaign(campaign_id)


def update_ad_budget(campaign_id: str, adset_id: str, daily_budget: float):
    """Changes spend on a possibly-live campaign — gate it like activation."""
    facebook_ads_tool.update_daily_budget(campaign_id, adset_id, daily_budget)


def ad_campaign_status(campaign_id: str, adset_id: str, ad_id: str) -> dict:
    return facebook_ads_tool.get_campaign_status(campaign_id, adset_id, ad_id)


def ad_insights(object_id: str, date_preset: str = "maximum") -> dict:
    return facebook_ads_tool.get_insights(object_id, date_preset)


def ad_audience_estimate(countries: list = None) -> dict:
    return facebook_ads_tool.get_audience_estimate(countries)
