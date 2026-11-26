"""Pydantic request/response models for the FastAPI backend. Field names
match the original Flask app's JSON contracts so the frontend
don't need to know anything changed under the hood."""
from typing import Optional

from pydantic import BaseModel


class GenerateRequest(BaseModel):
    company_name: str = ""
    product_description: str = ""
    ad_idea: str = ""
    event_context: Optional[str] = None
    company_url: Optional[str] = None


class RetryEventRequest(BaseModel):
    company_name: str = ""
    company_url: str = ""


class GenerateImageRequest(BaseModel):
    company_name: str = ""
    instagram_copy: str = ""
    image_headline: str = ""
    event_context: str = ""
    company_details: dict = {}
    logo_url: Optional[str] = None
    custom_prompt: str = ""
    # Printed as small plain text near the bottom of the poster in place of
    # a CTA button (an image can't actually be clickable) — per-request,
    # overriding settings.brand_contact_url if both are set. Falls back to
    # that deployment-wide setting if left blank here.
    contact_url: str = ""


class FlyerRequest(BaseModel):
    """POST /flyer-sample and /generate-flyer. template is generic / service /
    webinar (flyer_templates.json); fields are that template's inputs.
    campaign is the generated campaign's context (company_name,
    instagram_copy, image_headline, event_context, company_details), used
    only by the Generic template's artwork prompt. image_model is the
    OpenAI image model picked in Ad Studio (GET /image-models); empty uses
    the active provider chain."""
    template: str = "generic"
    fields: dict = {}
    campaign: dict = {}
    image_model: str = ""


class PromptImageRequest(BaseModel):
    """POST /generate-from-prompt (Ad Studio's Generic playground). prompt is
    used word for word; attachments are [{"name", "data"}] with data the
    file base64-encoded (images, or ZIPs of images); image_model as in
    FlyerRequest (empty = OPENAI_IMAGE_MODEL)."""
    prompt: str = ""
    attachments: list[dict] = []
    image_model: str = ""


class SwitchProviderRequest(BaseModel):
    provider: str


class PostRequest(BaseModel):
    caption: str = ""
    image_url: str = ""


class CreateFacebookAdRequest(BaseModel):
    """Creates a draft (PAUSED) Meta ad campaign — see
    tools/facebook_ads_tool.py. image_url is a local /static path, same
    convention as PostRequest."""
    name: str = ""
    image_url: str = ""
    message: str = ""
    link: str = ""
    headline: str = ""
    description: str = ""
    # In the ad account's currency (FACEBOOK_AD_CURRENCY). daily_budget_usd
    # is the old field name, still accepted.
    daily_budget: float = 0.0
    daily_budget_usd: float = 0.0
    # Empty -> FACEBOOK_AD_COUNTRIES from .env.
    countries: list[str] = []
    start_time: Optional[str] = None
    end_time: Optional[str] = None


class ActivateFacebookAdRequest(BaseModel):
    campaign_id: str
    adset_id: str
    ad_id: str
    # Checked against settings.campaign_execution_password server-side —
    # this is the one call that spends real money.
    password: str = ""


class FacebookAdIdsRequest(BaseModel):
    campaign_id: str
    adset_id: str = ""
    ad_id: str = ""


class UpdateFacebookAdBudgetRequest(BaseModel):
    campaign_id: str
    adset_id: str = ""
    daily_budget: float
    # Raising a live campaign's budget spends more money — same gate as
    # activation.
    password: str = ""


class FacebookAdInsightsRequest(BaseModel):
    object_id: str
    date_preset: str = "maximum"


class FacebookAudienceEstimateRequest(BaseModel):
    countries: list[str] = []


class CreateLinkedInAdRequest(BaseModel):
    """Creates a draft (DRAFT status) LinkedIn ad campaign promoting an
    already-published post — see tools/linkedin_ads_tool.py."""
    name: str = ""
    share_urn: str = ""
    daily_budget_usd: float = 0.0
    country_code: str = "US"
    start_time_ms: int = 0
    end_time_ms: Optional[int] = None


class ActivateLinkedInAdRequest(BaseModel):
    campaign_group_urn: str
    campaign_urn: str
    creative_urn: str
    # Checked against settings.campaign_execution_password server-side —
    # this is the one call that spends real money.
    password: str = ""
