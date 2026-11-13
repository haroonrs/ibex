# leadscraping-backend

Standalone FastAPI lead-sourcing service (the V2 pipeline: free-source discovery, evidence-first enrichment, Lead Hub hand-off). This folder can be moved or maintained as its own repository. It requires no frontend or original-project files.

## Local setup (PowerShell)

Run from this folder using Python 3.11 or 3.12:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
Copy-Item .env.example .env
```

Configure provider keys and the optional Lead Hub URL in your new .env, then start:

```powershell
uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

Health: http://localhost:8000/health. API documentation: http://localhost:8000/docs. Point the Growth Suite frontend's `LEAD_SOURCE_BACKEND_URL` at this service.

Original credentials and generated lead data have not been copied. Configure the providers needed by your campaigns; cloud model calls require valid credentials, and local Ollama requires a reachable Ollama service.

## V2 sourcing runs: speed, progress and cost

`POST /v2/sourcing-jobs` takes the same body as `POST /v2/run-sourcing-campaign` and returns `202 {job_id}` at once; the run continues in the background. Poll `GET /v2/sourcing-jobs/{job_id}` (every couple of seconds) for `{status: running|succeeded|failed, stage: starting|discovering|enriching|finishing|done, progress, elapsed_seconds, usage, error}`. While running it also returns `leads` (the best leads so far); once succeeded, `result` holds the same body the synchronous endpoint returns. Jobs live in this process's memory (`SOURCING_JOB_TTL_SECONDS` after they finish), so with several instances behind a load balancer, polls must reach the one that started the job (one task, or sticky sessions). At most `MAX_RUNNING_SOURCING_JOBS` runs at once (429 beyond that).

How a V2 run works (`orchestration/lead_pipeline.py`):

- **Discovery** (`discovery_v2.py`): every provider for every city × industry, with the state added to each search ("Irvine, California"). Searches run `DISCOVERY_CONCURRENCY` at a time, merged in plan order so earlier providers fill the target first. Providers, all free unless noted:
  - `yellow_pages` (`tools/yellow_pages.py`, US only): Yellow Pages search pages fetched with a browser fingerprint (curl_cffi); ~30 businesses per page, nearly all with a phone, most with a website. The main source. Yellow Pages (Cloudflare) answers HTTP 403 to cloud-provider IP addresses such as AWS, so on a server set `YELLOW_PAGES_PROXY_URL` to a US residential proxy (`http://user:password@host:port`); only these search requests use it, and each page is tried up to `YELLOW_PAGES_PROXY_ATTEMPTS` times. Unset, it connects directly.
  - `overture` (`tools/overture_places.py`, worldwide): Overture Maps places, an open dataset read straight from its public S3 bucket with DuckDB (no key; the newest release unless `OVERTURE_RELEASE` is set). The city's bounding box comes from Nominatim; businesses are matched to the industry by Overture category names. Dropped: closed businesses, records below `OVERTURE_MIN_CONFIDENCE` (0.7), records with no phone, website or email, link shorteners and social pages given as a website, and (US searches) emails on a foreign country domain. Quality is uneven (a few percent of records are junk or wrong), so the later steps still verify what they use. A state-wide search is skipped (`OVERTURE_MAX_SPAN_DEGREES`). Tested on Irvine restaurants: about 88% had a phone and 86% a website. `OVERTURE_PLACES_PATH` points at a local copy.
  - `foursquare` (`tools/foursquare_places.py`, US only): Foursquare Open Source Places (Apache 2.0, 100M+ places) read through Foursquare's Iceberg catalog with DuckDB. Needs a free access token from the Foursquare Places Portal in `FOURSQUARE_PLACES_TOKEN`; without it the source is skipped. A whole city is read once (about 45 s, tens of thousands of rows) and reused for `FOURSQUARE_CACHE_SECONDS`, so later industries in the same city are instant. Dropped: closed, duplicate and flagged places, places with no phone, website or email, places not refreshed for `FOURSQUARE_MAX_AGE_DAYS` (default 3 years; 0 keeps all), link shorteners and social pages given as a website, and foreign-domain emails. Tested on Irvine restaurants: 1,813 listings, of which 929 were open with a phone or email (483 of those phone numbers were not in Overture). The data's own quality is uneven; the later steps still verify what they use.
  - `openstreetmap` (`tools/openstreetmap.py`, worldwide): Nominatim finds the city, Overpass returns businesses tagged for the industry (industry → OSM tags mapping in the file; cuisines/diets for food specialties) with any phone, email, website. Coverage is uneven (thin in many US suburbs, good in Europe); the public Overpass servers get busy, so after they all fail it's skipped for 5 minutes.
  - `web_search`, `chambers`, `sulekha`: organic results from the free search chain (below); list pages and articles are rejected.
- **Free search chain** (`tools/search_chain.py`), used by discovery and enrichment: `SEARCH_PROVIDERS` in order until one has results: `searxng` (self-hosted SearXNG, `SEARXNG_URL`, ~1 s; config in `deploy/searxng/`), `ddgs` (DuckDuckGo/Bing/Yahoo via the DDGS library, no key, 3–7 s), then `tavily` / `brave` if their free-tier keys are set. A failing or rate-limited provider is skipped for `SEARCH_PROVIDER_COOLDOWN_SECONDS`; results are cached for an hour.
- **Enrichment** (`enrichment.py`): batches of `enrichment_batch_size` businesses, `enrichment_concurrency` batches at once, stopping once enough leads are found. For each business, plain code scrapes its website and contact pages (browser-like headers, then Scrapling, Crawl4AI and Playwright for blocked or JavaScript sites), looks up its own site when the source is a directory (accepted only if the domain or title matches the business name), and searches `"@domain"` when the site shows no email. With `find_decision_makers` it also reads the team/about page (main text via Trafilatura) and runs an owner/decision-maker search and a LinkedIn profile search. Then **one** model call per batch (`prompts/lead_extractor_agent.yaml`, no tools) turns that evidence into leads. This replaced the tool-calling Lead Puller agent for V2, which made one model round trip per page visited and re-sent the whole conversation each time: on a 5-lead test it made ~350 calls in 8+ minutes without finishing; the new step took ~35 s and ~10K tokens. A failed batch is logged and counted in `discovery_metrics.enrichment_errors`; the run fails only if every batch fails. Implausible US/Canada phone numbers are dropped. The model's output is checked against the evidence (`ground_leads`): an email or phone no scraped page or directory listed is removed, and a decision maker needs a full name found in the evidence that isn't a business name.
- **Extraction mode** (`LEAD_EXTRACTION_MODE`): `ai` (default) as above; if the model call fails (rate limit, outage), the batch's leads are built by rules instead. `rules` skips the model entirely (zero AI cost): leads get the directory/website phone, the business's own email (general mailbox preferred) and company LinkedIn, but no decision makers or specialty check.
- **Model**: the contact step uses `LEAD_PULLER_OPENAI_MODEL_ID` (default `gpt-4o-mini`: far cheaper, and a much higher tokens-per-minute limit than `gpt-4o`, which parallel batches need).
- **Usage and cost** (`usage.py`): every run reports `run_summary.usage` with tokens, model calls, `free_searches`, `directory_pages`, free-tier API searches (`tavily_searches`, `brave_searches`) and estimated USD cost from list prices in settings (`LLM_PRICES_PER_MILLION`, `*_COST_PER_SEARCH`; override in `.env`, prices change). These are estimates, not billing data. With the free providers a 10-lead run costs about $0.004–0.006 (AI only), down from ~$0.23 when discovery used a paid search API; in `rules` mode, $0.

## Lead Hub hand-off

The service does not write to the database. Leads reach the Lead Hub only after a person approves them: the frontend sends the reviewed leads of a run to `POST /export-to-lead-hub` (`{campaign, run_summary, leads}` from the sourcing response; returns `{sent, message}`, or 503 if `LEAD_HUB_API_URL` is unset and 502 if the Lead Hub rejects them). A sourcing request with `persist_to_database: true` (the API default) also sends every lead automatically; the frontend sends `false`. Either way, the leads are sent to the Lead Hub API (`leadhubexport`) as one bulk `POST /webScrapingLeads` request; see `lead_hub.py` for the mapping. Each lead is sent as a `company` lead, with the business under `company` and the decision maker, when found, as the person. Campaign, run, score and source details go under `sourcing`, which the Lead Hub keeps in `raw_payload`. Lead sources (the discovered directories and pages) are not sent. For automatic sends the result is reported in `run_summary.database_saved` / `database_message`; a failed hand-off never fails the run.

## Docker

After configuring .env:

```powershell
docker compose up --build
```

The image installs Chromium and its OS dependencies. For services outside the container, use reachable hostnames; localhost points to the container itself.

## Checks

```powershell
python -m unittest discover -s tests -v
```

Keep commands rooted in this directory so .env resolves consistently. Tests use the service dependencies above.
