"""FastAPI backend. Same endpoints/JSON contracts as the original Flask
app.py, now backed by the agents/skills/tools/prompts structure. This file
is the HTTP transport over agents/orchestrator.py and agents/image_agent.py
for the Growth Suite frontend's Ad Studio page (separate Next.js repo).

One behavioral change from the original app: there's no more
`provider_switched` response for text generation. The old app made the
client re-submit /generate after one provider's keys were exhausted and it
switched to another mid-request. Text generation is OpenAI-only now
(core.model_router, gpt-4o-mini by default) — /generate either succeeds or
returns `exhausted: true` if OpenAI fails after all configured retries."""
import hmac
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ibex_api.modules.ad_studio.agents import facebook_agent, flyer_agent, image_agent, instagram_agent, linkedin_agent, orchestrator
from ibex_api.modules.ad_studio.backend.schemas import (ActivateFacebookAdRequest, ActivateLinkedInAdRequest, CreateFacebookAdRequest,
                              CreateLinkedInAdRequest, FacebookAdIdsRequest, FacebookAdInsightsRequest,
                              FacebookAudienceEstimateRequest, FlyerRequest, GenerateImageRequest, GenerateRequest, PostRequest,
                              PromptImageRequest, RetryEventRequest, SwitchProviderRequest, UpdateFacebookAdBudgetRequest)
from ibex_api.modules.ad_studio.core.config import settings
from ibex_api.modules.ad_studio.core.flyer_templates import ASSET_DIR, load_config as load_flyer_config, public_config
from ibex_api.modules.ad_studio.core.image_models import get_providers, load_config
from ibex_api.modules.ad_studio.core.model_router import AllProvidersExhaustedError, call_counter
from ibex_api.modules.ad_studio.tools.facebook_ads_tool import FacebookAdsError
from ibex_api.modules.ad_studio.tools.facebook_tool import refresh_facebook_token
from ibex_api.modules.ad_studio.tools.image_provider_tools import ProviderFailedError, list_openai_image_models
from ibex_api.modules.ad_studio.tools.linkedin_ads_tool import LinkedInAdsError
from ibex_api.modules.ad_studio.tools.linkedin_tool import check_linkedin_token_expiry

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_STATIC_DIR = os.path.join(_ROOT_DIR, "static")
os.makedirs(_STATIC_DIR, exist_ok=True)

app = FastAPI(title="Ad Generator API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allow_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

# company_name/url -> {"company_data": {...}, "website_url": str}
company_cache: dict = {}


@app.on_event("startup")
def _startup():
    try:
        settings.refresh_from_aws_secrets()
    except Exception as e:
        print(f"[startup] AWS secrets refresh failed (non-fatal): {e}")
    try:
        refresh_facebook_token()
    except Exception as e:
        print(f"[startup] facebook token refresh failed (non-fatal): {e}")
    try:
        check_linkedin_token_expiry()
    except Exception as e:
        print(f"[startup] linkedin token check failed (non-fatal): {e}")


@app.get("/")
def index():
    return {
        "service": "ad-generator-backend",
        "status": "ok",
        "docs": "/docs",
        "note": "The UI is the Growth Suite frontend's Ad Studio page (separate Next.js app).",
    }


@app.get("/privacy-policy")
def privacy_policy():
    return FileResponse(os.path.join(_ROOT_DIR, "privacy_policy.html"))


def _resolve_local_image_path(image_url: str) -> str:
    if "static/" in image_url:
        return "static/" + image_url.split("static/")[-1].split("?")[0]
    return image_url.lstrip("/").split("?")[0]


def _check_execution_password(password: str) -> str:
    """Gate for the two endpoints that actually spend money. Returns an
    error string if the check fails, or "" if it passes. Fails closed: an
    unconfigured CAMPAIGN_EXECUTION_PASSWORD blocks activation entirely
    rather than allowing it through on an empty/missing password."""
    if not settings.campaign_execution_password:
        return "Campaign execution is locked: CAMPAIGN_EXECUTION_PASSWORD is not configured."
    if not password or not hmac.compare_digest(password, settings.campaign_execution_password):
        return "Incorrect execution password."
    return ""


@app.post("/generate")
def generate(req: GenerateRequest):
    try:
        cache_key = (req.company_url or req.company_name).lower().strip()

        result = orchestrator.run_campaign(
            company_name=req.company_name,
            product_description=req.product_description,
            ad_idea=req.ad_idea,
            event_context=req.event_context,
            company_url=req.company_url,
        )
        company_cache[cache_key] = {
            "company_data": result["company_data"],
            "website_url": result["website_url"],
        }

        ads = result["ads"]
        return {
            "success": True,
            "ads": ads,
            "detected_company_name": result["company_name"],
            "detected_event": result["detected_event"],
            "company_details": result["company_data"],
            "website_url": result["website_url"],
            "image_headline": ads.get("image_headline", ""),
            "quality_score": ads.get("quality_score", 0),
            "quality_reason": ads.get("quality_reason", ""),
        }

    except AllProvidersExhaustedError as e:
        return JSONResponse({"success": False, "exhausted": True, "error": str(e)})
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.post("/retry-event")
def retry_event(req: RetryEventRequest):
    try:
        cache_key = (req.company_url or req.company_name).lower().strip()
        if cache_key not in company_cache:
            return JSONResponse(
                {"success": False, "error": "No cached company data. Please generate from scratch first."},
                status_code=400,
            )

        cached = company_cache[cache_key]
        result = orchestrator.run_campaign(
            company_name=req.company_name,
            company_data=cached["company_data"],
            website_url=cached["website_url"],
        )

        ads = result["ads"]
        return {
            "success": True,
            "ads": ads,
            "detected_company_name": result["company_name"],
            "detected_event": result["detected_event"],
            "company_details": result["company_data"],
            "website_url": result["website_url"],
            "image_headline": ads.get("image_headline", ""),
            "quality_score": ads.get("quality_score", 0),
            "quality_reason": ads.get("quality_reason", ""),
        }

    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.post("/generate-image")
def generate_image(req: GenerateImageRequest):
    try:
        display_path, clean_path, prompt_used = image_agent.generate_ad_image(
            req.company_name, req.instagram_copy, req.image_headline,
            req.event_context, req.company_details, req.logo_url,
            custom_prompt=req.custom_prompt.strip() or None,
            contact_url=req.contact_url.strip() or None,
            static_dir=_STATIC_DIR,
        )

        config = load_config()
        provider = config.get("active_provider", "openai_image")

        return {
            "success": True,
            "image_url": "/static/" + os.path.basename(display_path),
            "clean_image_url": "/static/" + os.path.basename(clean_path),
            "provider": provider,
            "prompt": prompt_used,
        }

    except ProviderFailedError as e:
        return JSONResponse({
            "success": False,
            "provider_failed": True,
            "failed_provider": e.failed_provider,
            "next_provider_name": e.next_provider_name,
            "next_provider_label": e.next_provider_label,
            "error": str(e),
        })
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


# ---------------------------------------------------------------------------
# Templated flyers (Generic / Service / Webinar) — see agents/flyer_agent.py
# and flyer_templates.json.
# ---------------------------------------------------------------------------

@app.get("/flyer-templates")
def flyer_templates():
    return {"success": True, **public_config()}


@app.get("/flyer-assets/{name}")
def flyer_asset(name: str):
    # Only files named in flyer_templates.json, never an arbitrary path.
    files = {a["file"] for a in load_flyer_config()["assets"].values()}
    if name not in files:
        return JSONResponse({"success": False, "error": "Unknown asset"}, status_code=404)
    return FileResponse(os.path.join(ASSET_DIR, name))


@app.post("/flyer-sample")
def flyer_sample(req: FlyerRequest):
    """The template layout with placeholders; never calls an AI model."""
    try:
        return {"success": True, "image": flyer_agent.sample(req.template, req.fields)}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)


@app.post("/generate-flyer")
def generate_flyer(req: FlyerRequest):
    try:
        model = req.image_model.strip()
        if model and model not in {m["id"] for m in _image_models()["models"]}:
            return JSONResponse({"success": False, "error": f"Image model {model!r} is not available. Pick another one."},
                                status_code=400)
        result = flyer_agent.generate_flyer(req.template, req.fields, req.campaign, static_dir=_STATIC_DIR,
                                            image_model=model or None)
        url = "/static/" + os.path.basename(result["path"])
        return {
            "success": True,
            "template": req.template,
            "image_url": url,
            "clean_image_url": url,
            "provider": result["provider"],
            "prompt": result["prompt"],
            "inputs": result["inputs"],
        }
    except flyer_agent.FlyerValidationError as e:
        return JSONResponse({"success": False, "error": str(e), "field_errors": e.field_errors})
    except ProviderFailedError as e:
        return JSONResponse({
            "success": False,
            "provider_failed": True,
            "failed_provider": e.failed_provider,
            "next_provider_name": e.next_provider_name,
            "next_provider_label": e.next_provider_label,
            "error": str(e),
        })
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.post("/generate-from-prompt")
def generate_from_prompt(req: PromptImageRequest):
    """Ad Studio's Generic playground: the user's prompt word for word, with
    optional attached images (or ZIPs of images) as references. Same
    response shape as /generate-flyer for template "generic"."""
    try:
        model = req.image_model.strip()
        if model and model not in {m["id"] for m in _image_models()["models"]}:
            return JSONResponse({"success": False, "error": f"Image model {model!r} is not available. Pick another one."},
                                status_code=400)
        result = flyer_agent.generate_from_prompt(req.prompt, req.attachments, static_dir=_STATIC_DIR,
                                                  image_model=model or None)
        url = "/static/" + os.path.basename(result["path"])
        return {
            "success": True,
            "template": "generic",
            "image_url": url,
            "clean_image_url": url,
            "provider": result["provider"],
            "prompt": result["prompt"],
            "references": result["references"],
        }
    except flyer_agent.AttachmentError as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


def _image_models():
    """OpenAI's current image models (tools/image_provider_tools), or, if
    OpenAI can't be reached, the configured ones marked live=False."""
    try:
        models = list_openai_image_models()
        live, error = True, ""
    except Exception as e:
        print(f"[image-models] could not list OpenAI models: {e}")
        configured = [settings.openai_image_model, settings.openai_fallback_image_model,
                      settings.openai_last_resort_image_model]
        models = [{"id": m, "created": 0} for m in dict.fromkeys(m for m in configured if m)]
        live, error = False, str(e)
    ids = [m["id"] for m in models]
    default = settings.openai_image_model if settings.openai_image_model in ids else (ids[0] if ids else "")
    return {"models": models, "default": default, "live": live, "error": error}


@app.get("/image-models")
def image_models():
    """The image-model dropdown's options: every image model OpenAI lists
    for this key right now (newest first), plus the default
    (OPENAI_IMAGE_MODEL when it is still listed)."""
    return {"success": True, **_image_models()}


@app.post("/switch-image-provider")
def switch_image_provider(req: SwitchProviderRequest):
    try:
        from ibex_api.modules.ad_studio.core.image_models import save_active_provider
        save_active_provider(req.provider)
        return {"success": True, "provider": req.provider}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.get("/get-image-providers")
def get_image_providers():
    try:
        config = load_config()
        providers = get_providers(config)
        active = config.get("active_provider", "openai_image")
        return {"success": True, "providers": providers, "active": active}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.post("/post-to-instagram")
def post_instagram(req: PostRequest):
    try:
        local_path = _resolve_local_image_path(req.image_url)
        print(f"[instagram] local path resolved: {local_path}")
        if not os.path.exists(local_path):
            return JSONResponse({"success": False, "error": f"Image file not found: {local_path}"}, status_code=400)
        post_id = instagram_agent.post(local_path, req.caption)
        return {"success": True, "post_id": post_id}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.post("/post-to-facebook")
def post_facebook(req: PostRequest):
    try:
        local_path = _resolve_local_image_path(req.image_url)
        print(f"[facebook] local path resolved: {local_path}")
        if not os.path.exists(local_path):
            return JSONResponse({"success": False, "error": f"Image file not found: {local_path}"}, status_code=400)
        post_id = facebook_agent.post(local_path, req.caption)
        return {"success": True, "post_id": post_id}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.post("/post-to-linkedin")
def post_linkedin(req: PostRequest):
    try:
        local_path = _resolve_local_image_path(req.image_url)
        print(f"[linkedin] local path resolved: {local_path}")
        if not os.path.exists(local_path):
            return JSONResponse({"success": False, "error": f"Image file not found: {local_path}"}, status_code=400)
        post_id = linkedin_agent.post(local_path, req.caption)
        return {"success": True, "post_id": post_id}
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


# ---------------------------------------------------------------------------
# Paid ad management (Meta + LinkedIn Marketing APIs). Every campaign these
# create is forced to PAUSED (Meta) / DRAFT (LinkedIn) — activation is a
# separate endpoint the frontend only calls after explicit human
# confirmation. See tools/facebook_ads_tool.py / tools/linkedin_ads_tool.py.
# ---------------------------------------------------------------------------

@app.post("/create-facebook-ad-campaign")
def create_facebook_ad_campaign(req: CreateFacebookAdRequest):
    try:
        local_path = _resolve_local_image_path(req.image_url)
        if not os.path.exists(local_path):
            return JSONResponse({"success": False, "error": f"Image file not found: {local_path}"}, status_code=400)
        result = facebook_agent.create_ad_campaign(
            req.name, local_path, req.message, req.link, req.daily_budget or req.daily_budget_usd,
            req.countries or None, req.start_time, req.end_time, req.headline, req.description,
        )
        return {"success": True, **result}
    except FacebookAdsError as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


def _facebook_ads_call(fn, *args):
    """Shared error handling for the read/pause/budget Meta ads endpoints."""
    try:
        return {"success": True, "data": fn(*args)}
    except FacebookAdsError as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.get("/facebook-ad-config")
def facebook_ad_config():
    return {"success": True, "data": facebook_agent.ad_config()}


@app.post("/facebook-ad-audience-estimate")
def facebook_ad_audience_estimate(req: FacebookAudienceEstimateRequest):
    return _facebook_ads_call(facebook_agent.ad_audience_estimate, req.countries or None)


@app.post("/facebook-ad-campaign-status")
def facebook_ad_campaign_status(req: FacebookAdIdsRequest):
    return _facebook_ads_call(facebook_agent.ad_campaign_status, req.campaign_id, req.adset_id, req.ad_id)


@app.post("/facebook-ad-insights")
def facebook_ad_insights(req: FacebookAdInsightsRequest):
    return _facebook_ads_call(facebook_agent.ad_insights, req.object_id, req.date_preset)


@app.post("/pause-facebook-ad-campaign")
def pause_facebook_ad_campaign(req: FacebookAdIdsRequest):
    # No password: pausing only ever stops spend.
    return _facebook_ads_call(facebook_agent.pause_ad_campaign, req.campaign_id)


@app.post("/update-facebook-ad-budget")
def update_facebook_ad_budget(req: UpdateFacebookAdBudgetRequest):
    password_error = _check_execution_password(req.password)
    if password_error:
        return JSONResponse({"success": False, "error": password_error}, status_code=403)
    return _facebook_ads_call(facebook_agent.update_ad_budget, req.campaign_id, req.adset_id, req.daily_budget)


@app.post("/activate-facebook-ad-campaign")
def activate_facebook_ad_campaign(req: ActivateFacebookAdRequest):
    password_error = _check_execution_password(req.password)
    if password_error:
        return JSONResponse({"success": False, "error": password_error}, status_code=403)
    try:
        facebook_agent.activate_ad_campaign(req.campaign_id, req.adset_id, req.ad_id)
        return {"success": True}
    except FacebookAdsError as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.post("/create-linkedin-ad-campaign")
def create_linkedin_ad_campaign(req: CreateLinkedInAdRequest):
    try:
        result = linkedin_agent.create_ad_campaign(
            req.name, req.share_urn, req.daily_budget_usd, req.country_code, req.start_time_ms, req.end_time_ms,
        )
        return {"success": True, **result}
    except LinkedInAdsError as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.post("/activate-linkedin-ad-campaign")
def activate_linkedin_ad_campaign(req: ActivateLinkedInAdRequest):
    password_error = _check_execution_password(req.password)
    if password_error:
        return JSONResponse({"success": False, "error": password_error}, status_code=403)
    try:
        linkedin_agent.activate_ad_campaign(req.campaign_group_urn, req.campaign_urn, req.creative_urn)
        return {"success": True}
    except LinkedInAdsError as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.get("/call-count")
def get_call_count():
    return {"count": call_counter["count"]}
