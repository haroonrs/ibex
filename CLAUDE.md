# CLAUDE.md

Repo map and conventions for future Claude Code sessions working on this project.

## What this is

A multi-agent ad-generation app: given a company (name and/or URL), it researches the brand, picks an event to tie the campaign to (India/US festival or national holiday first, trending news otherwise), writes platform ad copy, generates a background image, and can post to Instagram/Facebook/LinkedIn. FastAPI backend only: the UI is the Growth Suite frontend (separate `frontend` repo, Next.js), whose Ad Studio page calls this API through its `/api/ad/*` proxy. Keep request/response contracts stable, or update that frontend's Ad Studio page and proxy allow-list with them.

## Layering — respect this when adding code

```
core/    <- tools/  <- skills/  <- agents/  <- backend/
```

- **`core/`**: `config.py` (all env vars — add new ones here, never `os.getenv` scattered elsewhere; also owns `refresh_from_aws_secrets()`, the AWS Secrets Manager overlay for static app secrets, called once at backend startup), `prompt_loader.py` (yaml -> filled string), `model_router.py` (OpenAI-only text generation), `agno_models.py` (bridges to a real `agno.agent.Agent`, also OpenAI-only), `image_models.py` (image provider config, from `image_config.json`).
- **`tools/`**: one atomic capability per file — a single API call or a tight cluster of them (scraping, RSS, festival lookup, S3, AWS secrets, one social platform's posting API, image-provider calls). No LLM calls here. `facebook_ads_tool.py` / `linkedin_ads_tool.py` are the paid-campaign counterparts to `facebook_tool.py` / `linkedin_tool.py`'s organic posting — separate Marketing API credentials, and every campaign they create is hard-coded to a non-serving status (`PAUSED`/`DRAFT`); see README's "Paid ad management" section before touching either.
- **`skills/`**: composed capability built from tools + the LLM router — "research a company" (scrape + AI-analyze), "pick an event" (festival check + trending fallback), "composite an ad image" (prompt build + PIL compositing). These are where an Agno Agent actually gets constructed and `.run()` (via `core/agno_models.build_agno_agent`, falling back to `core/model_router.generate_text` on any failure).
- **`agents/`**: the public, per-agent entry points `agents/orchestrator.py` calls in sequence. `research_agent.py` / `event_agent.py` are thin wrappers over their skill. The three platform agents (`instagram_agent.py`, `facebook_agent.py`, `linkedin_agent.py`) each call the shared `agents/_common.generate_platform_copy()` helper with their own `prompts/ad_copy_<platform>.yaml` and expose `post()`. TikTok and X/Twitter were removed (not used). `facebook_agent.py` / `linkedin_agent.py` additionally expose `create_ad_campaign()` (always a draft) / `activate_ad_campaign()` (the one call that spends money — call only after explicit human confirmation), thin wrappers over the `*_ads_tool.py` modules above. `image_agent.py` wraps the image skill + provider tools, and applies this deployment's brand-asset overrides (`settings.brand_logo_url`/`brand_ceo_photo_url`/etc. — see README's "Brand assets" section) before building the prompt and compositing.
- **`prompts/`**: every LLM prompt as `{system, user}` yaml, loaded via `core/prompt_loader.render(name, **kwargs)` (str.format-style `{placeholders}`, missing keys render as empty string rather than raising). `prompts/image_poster_prompt.yaml` is the one that matters for images — it's what asks gpt-4o-mini to write the full poster-design brief (headline/bullets/CTA/layout) that the image model then renders directly.

## Adding a new platform agent

1. Add `prompts/ad_copy_<platform>.yaml` with `system`/`user` keys (copy an existing one, adjust the caption spec).
2. Add `agents/<platform>_agent.py` with a `write_copy(**brief) -> str` that calls `agents._common.generate_platform_copy("ad_copy_<platform>", complexity="high", **brief)`. Add a `post()` too if there's a posting API — put the actual API call in a new `tools/<platform>_tool.py` first.
3. Wire it into `agents/orchestrator.py`'s `ads = {...}` dict, then add the platform to the Growth Suite frontend's Ad Studio page.

## Adding/editing a prompt

Just edit the relevant `prompts/*.yaml` — no code change needed unless you're adding a new `{placeholder}`, in which case update the `render(...)` call site to pass it.

## LLM router — OpenAI only, two tiers

`core/model_router.generate_text(prompt, system_prompt, complexity="low"|"high")`: `"low"` -> `settings.openai_text_model` (`gpt-4o-mini`) for short/low-risk generations; `"high"` -> `settings.openai_high_end_text_model` (`gpt-5.5` by default) for brand-sensitive/creative work — ad copy, company research, event selection, and the image poster-prompt writer. `core/agno_models.py` mirrors the same tiering. Newer OpenAI models reject the legacy `max_tokens` param and need `max_completion_tokens` instead — the router just uses `max_completion_tokens` for every call, since `gpt-4o-mini` accepts it too. Images go through `core/image_models.py` + `tools/image_provider_tools.py`, also OpenAI-only, a 3-tier chain: `gpt-image-2.5-sunburst` -> `gpt-image-1` -> `dall-e-3`. The image model draws the *entire* poster (headline/bullets/CTA/icons) directly — `skills/image_compositing_skill.py`'s `_build_ai_poster_prompt()` writes that poster brief using the high-tier text model. See `core/model_router.py`'s module docstring and `README.md`'s "LLM router"/"Image models"/"Secrets" sections for the full picture, including how `OPENAI_API_KEY` and the Facebook/LinkedIn app secrets get overlaid from AWS Secrets Manager in a deployed environment via `core.config.Settings.refresh_from_aws_secrets()`.

## Flyer templates (Ad Studio's image step)

Ad Studio's image step uses three templates (Generic / Service / Webinar), not the full-poster flow: `agents/flyer_agent.py` -> `skills/flyer_compositing_skill.py`. **Generic** is a blank canvas (`layout.blank`): no logo, text, watermark or footer; the generated image fills the whole flyer, from the `image_prompt` field exactly as typed (no rules appended), else an AI-written picture-only prompt with no brand settings (`prompts/generic_image_prompt.yaml` + no-text rule). For **Service / Webinar** the image model draws only the middle artwork (`prompts/flyer_artwork_prompt.yaml`, always ending with cut-out-on-white and no-text rules), which is multiply-blended into the page with feathered edges so the watermark shows around the subject: a huge faint word behind the header per template (`layout.watermark_word`) and a repeated outlined phrase across the artwork band (the `watermark` field, else a template default, `watermark_phrase()`); the saved logo/badge/speaker/credential/icon assets (`assets/flyers/`), headline text (emoji drawn in color from the bundled Noto Color Emoji font; text over a field's max length is cut at a sentence/word end, `core/flyer_templates.shorten`), dates/times (DST-aware via `zoneinfo`), contact strip and QR code (`tools/qr_tool.py`, encodes exactly the entered URL) are composed by PIL. Speaker name/title (Webinar) and contact email/website/phone (all templates) are ordinary fields in `group: "details"`, prefilled with the approved values as defaults and printed exactly as entered (the speaker photo and badges stay the saved assets). Fields, assets and pixel layout per template are data in `flyer_templates.json` (`core/flyer_templates.py` loads and validates). Endpoints: `GET /flyer-templates`, `GET /flyer-assets/{file}`, `POST /flyer-sample` (placeholder layout, never calls a model), `POST /generate-flyer` (validates, generates, saves `static/flyer_*.jpg` + a `.json` of the inputs; same `provider_failed` shape as `/generate-image`). `/generate-image` (full AI poster) is kept but no longer used by the frontend. Asset sources and which need higher-resolution originals: `assets/README.md`.

## Festival precedence

`skills/event_selection_skill.pick_best_event()` always calls `tools/festival_tool.get_upcoming_festival()` first. It reads the editable S3 event list first (bundled `prompts/festivals_static.yaml` if S3 fails), then the `holidays` package. Only when that returns `None` (no tracked India/US festival or holiday today or tomorrow) does it fall through to RSS headlines + AI ranking. If you're debugging "why didn't it use the trending story I expected", check this precedence first — it's working as designed if there's a festival match.

## Known soft spots

- The festival/event list has hand-entered lunar-calendar dates (Diwali, Dussehra, Eid) for 2026-2027 only. The live copy is the S3 file (`EVENTS_S3_KEY`, default `config/festivals.yaml` in the image bucket); `prompts/festivals_static.yaml` is the bundled backup in the same format. Extend both before those years pass.
- No automated tests exist yet. If you add one, put backend tests under `backend/tests/`, everything else mirrors the module it covers (e.g. `tools/tests/test_festival_tool.py`).
- `agents/orchestrator.py` and the platform copy agents haven't been exercised against real LLM calls yet (only import/boot-tested) — first real `/generate` run is worth watching closely for prompt/parsing issues.
