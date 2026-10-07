# leadscraping-backend

Standalone FastAPI lead-sourcing service, including agents, orchestration, scraping tools, prompts, skills, database support, and the CLI. This folder can be moved or maintained as its own repository. It requires no frontend or original-project files.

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

Health: http://localhost:8000/health. API documentation: http://localhost:8000/docs. Configure the separate frontend's BACKEND_URL to reach this service.

Original credentials and generated lead data have not been copied. Configure the providers needed by your campaigns; cloud model/discovery calls require valid credentials, and local Ollama requires a reachable Ollama service. The service retains the original API behavior.

## V2 sourcing runs: speed, progress and cost

`POST /v2/sourcing-jobs` takes the same body as `POST /v2/run-sourcing-campaign` and returns `202 {job_id}` at once; the run continues in the background. Poll `GET /v2/sourcing-jobs/{job_id}` (every couple of seconds) for `{status: running|succeeded|failed, stage: starting|discovering|enriching|finishing|done, progress, elapsed_seconds, usage, error}`. While running it also returns `leads` (the best leads so far); once succeeded, `result` holds the same body the synchronous endpoint returns. Jobs live in this process's memory (`SOURCING_JOB_TTL_SECONDS` after they finish), so with several instances behind a load balancer, polls must reach the one that started the job (one task, or sticky sessions). At most `MAX_RUNNING_SOURCING_JOBS` runs at once (429 beyond that).

How a V2 run works (`orchestration/lead_pipeline.py`):

- **Discovery** (`discovery_v2.py`): every provider for every city × industry, with the state added to each search ("Irvine, California"). Searches run `DISCOVERY_CONCURRENCY` at a time, merged in plan order so Google Places still fills the target first; Places detail lookups run in parallel. Yellow Pages category pages ("Best 30 ...") are rejected; only business listings count.
- **Enrichment** (`enrichment.py`): batches of `enrichment_batch_size` businesses, `enrichment_concurrency` batches at once, stopping once enough leads are found. For each business, plain code scrapes its website and contact pages, looks up its own site when the source is a directory, and (if `find_decision_makers`) runs one owner/decision-maker search. Then **one** model call per batch (`prompts/lead_extractor_agent.yaml`, no tools) turns that evidence into leads. This replaced the tool-calling Lead Puller agent for V2, which made one model round trip per page visited and re-sent the whole conversation each time: on a 5-lead test it made ~350 calls in 8+ minutes without finishing; the new step took ~35 s and ~10K tokens. A failed batch is logged and counted in `discovery_metrics.enrichment_errors`; the run fails only if every batch fails. Implausible US/Canada phone numbers are dropped.
- **Model**: the contact step uses `LEAD_PULLER_OPENAI_MODEL_ID` (default `gpt-4o-mini`: far cheaper, and a much higher tokens-per-minute limit than `gpt-4o`, which parallel batches need).
- **Usage and cost** (`usage.py`): every run reports `run_summary.usage` with tokens, model calls, SerpAPI searches, Google Places lookups and estimated USD cost from list prices in settings (`LLM_PRICES_PER_MILLION`, `SERPAPI_COST_PER_SEARCH`, `GOOGLE_PLACES_*_COST`; override in `.env`, prices change). These are estimates, not billing data. In test runs search calls, not tokens, were most of the cost (~$0.015 per SerpAPI search; one or two per business).

## Lead Hub hand-off

The service does not write to the database. Leads reach the Lead Hub only after a person approves them: the frontend sends the reviewed leads of a run to `POST /export-to-lead-hub` (`{campaign, run_summary, leads}` from the sourcing response; returns `{sent, message}`, or 503 if `LEAD_HUB_API_URL` is unset and 502 if the Lead Hub rejects them). A sourcing request with `persist_to_database: true` (the API default) also sends every lead automatically; the frontend sends `false`. Either way, the leads are sent to the Lead Hub API (`leadhubexport`) as one bulk `POST /webScrapingLeads` request; see `lead_hub.py` for the mapping. Each lead is sent as a `company` lead, with the business under `company` and the decision maker, when found, as the person. Campaign, run, score and source details go under `sourcing`, which the Lead Hub keeps in `raw_payload`. Lead sources (the discovered directories and pages) are not sent. For automatic sends the result is reported in `run_summary.database_saved` / `database_message`; a failed hand-off never fails the run.

## Docker

After configuring .env:

```powershell
docker compose up --build
```

The image installs Chromium and its OS dependencies. For services outside the container, use reachable hostnames; localhost points to the container itself.

## CLI and checks

```powershell
python main.py https://example.com
python -m unittest discover -s tests -v
```

Keep commands rooted in this directory so .env and relative output paths resolve consistently. SQL definitions are in sql/; database utilities are in scripts/. Tests use the service dependencies above.
