# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this folder is

The AGFinTax "Growth Suite": a Next.js frontend and five independent FastAPI backends. **This folder is not a git repository; each subfolder is its own**, with its own branches, dependencies, `.env` and Dockerfile. Run git and all project commands from inside the relevant subfolder. A change that crosses a contract needs a separate commit in each repo.

`frontend`, `ad-generator-baseline` and `zoho-export-backend` have their own CLAUDE.md with details not repeated here; read it before working there. For the other three, read the README. `frontend/AGENTS.md` also applies: it uses Next.js 16, which differs from older versions, so check `node_modules/next/dist/docs/` before writing Next code.

## Services

| Folder | Role | Local port | Frontend proxy | Frontend env var |
|---|---|---|---|---|
| `frontend` | UI and server-side proxies | 3000 | | |
| `ad-generator-baseline` | Ad copy, flyers, social posting, paid campaigns (OpenAI) | 8000 | `/api/ad` | `AD_GENERATOR_BACKEND_URL` → `BACKEND_BASE_URL` |
| `leadscraping-backend` | Lead Finder: discovery and enrichment | 8001 | `/api/lead` | `LEAD_SOURCE_BACKEND_URL` |
| `zoho-export-backend` | Zoho CRM Contacts, Campaigns lists and emails | 8002 | `/api/zoho` | `ZOHO_INTEGRATION_BACKEND_URL` |
| `bitrix-export-backend` | Reads Bitrix24 leads | 8003 | `/api/bitrix` | `BITRIX_EXPORT_BACKEND_URL` |
| `leadhub-export` | Lead Hub: the only service that uses the Postgres (RDS) database | 8004 | `/api/hub` | `LEAD_HUB_BACKEND_URL` |

Every backend defaults to port 8000; the ports above are the frontend's convention, so pass `--port`. The Bitrix and lead scraping backends reach the Lead Hub through their own `LEAD_HUB_API_URL` (use `http://localhost:8004` locally; the Bitrix README's `8002` example collides with the Zoho port).

## Commands

```powershell
# frontend (no tests; lint and build are the checks)
npm install; npm run dev
npm run lint
npm run build

# ad-generator-baseline (Python 3.12; pytest is not in requirements.txt)
uv venv --python 3.12
uv pip install -r backend/requirements.txt pytest
.\run.ps1 -m uvicorn backend.main:app --reload --port 8000
.\run.ps1 -m pytest
.\run.ps1 -m pytest backend/tests/test_generate_from_prompt.py::test_prompt_only_uses_text_to_image_word_for_word

# leadscraping-backend (Python 3.11 or 3.12; unittest; activate .venv first)
pip install -r requirements.txt; playwright install chromium
uvicorn backend.main:app --port 8001
python -m unittest discover -s tests -v
python -m unittest tests.test_lead_hub.LeadHubHandoffTests.test_maps_lead_to_web_scraping_record

# zoho-export-backend, bitrix-export-backend, leadhub-export (uv)
uv sync
uv run uvicorn zohoexport.api:app --port 8002
uv run uvicorn bitrixexport.api:app --port 8003
uv run uvicorn leadhubexport.app:app --port 8004
uv run pytest
uv run pytest tests/test_app.py::test_get_leads_queries_view_with_dates   # leadhub-export
```

`run.ps1` calls the base Python interpreter because Windows Smart App Control can block `.venv\Scripts\python.exe` ("An Application Control policy has blocked this file"). In the uv projects, run the module instead of the blocked launcher, e.g. `uv run python -m zohoexport`.

## How data flows

```
Lead Finder (leadscraping) ── /webScrapingLeads ──┐
Bitrix24 Export (bitrix) ──── /bitrixLeads ───────┼─> Lead Hub (leadhub-export, Postgres)
Upload (CSV, browser only) ── /fileUploadLeads ───┘        │ GET /leads, shown on the Lead Hub page
                                                           v
                              zoho-export: CRM Contacts ─> Campaigns lists ─> email campaigns
```

- **A person approves every lead.** Nothing reaches the Lead Hub or Zoho until someone ticks and confirms it. The frontend sends `persist_to_database: false` on sourcing runs because the backend's default is to send automatically.
- **Sources go through their own backend**, which posts to the Lead Hub. Two deliberate exceptions: Upload has no backend and posts straight to the Lead Hub, and the Lead Hub page calls the Zoho backend to sync Contacts. Otherwise, never point one module at another's backend.
- The Lead Hub accepts at most 1000 records per request, all-or-nothing, and upserts (web scraping and uploads by email, Bitrix by lead ID). Callers batch to that limit. It keeps each original record in `raw_payload`.
- The Lead Hub has no endpoint to record a Zoho sync, so `zoho_sync_status` doesn't change after one.
- `/zoomWebinarLeads` exists in the Lead Hub, but the frontend's Zoom import module is not built yet.

## Frontend and backend contracts

- The browser only calls `/api/{ad,lead,zoho,bitrix,hub}/*`. Each `frontend/src/app/api/<module>/[...path]/route.ts` forwards **only allow-listed endpoints**, each with a timeout. A new backend endpoint returns "Unknown endpoint" until it is added there.
- `proxyJson` (`frontend/src/lib/server/proxy.ts`) normally returns HTTP 200 with `{ok: true, data}` or `{ok: false, error}`, after keep-alive whitespace. Check `ok`, not the status; client code uses `callApi` in `src/lib/backend-result.ts`.
- No code is shared between projects. Contracts are documented in `frontend/README.md`, and some values (list prices, limits, ad countries) are mirrored by hand. When changing a request or response, update the backend, the proxy, the page and the docs together. `leadhub-export/samples/` is checked by its tests and must match the API.
- Only the Bitrix backend has its own (optional) API key. The others have no caller authentication and rely on the frontend's SSO and a private network.

## Things that are easy to break

- **Calls that affect real people or money:** sending Zoho campaigns, writing to or deleting from Zoho, social posting, and activating or re-budgeting ad campaigns. Don't call these against live accounts without explicit approval. Ad campaigns are always created as drafts (`PAUSED`/`DRAFT`); activation is a separate call gated by `CAMPAIGN_EXECUTION_PASSWORD`.
- **Bitrix tokens rotate:** every refresh invalidates the old refresh token and writes the new one to `.env` (or Secrets Manager when `BITRIX_TOKEN_SECRET_ID` is set). Run a single worker, and never run the CLI and API at once on the same credentials.
- **Zoho allows 10 token refreshes per 10 minutes:** keep the one shared client per process.
- **Lead sourcing jobs live in process memory:** polls must reach the instance that started the job, so run one task or use sticky sessions.
- **Lead Hub schema changes:** update `rds_lead_schema.sql` and add a file in `migrations/`, which is run by hand on existing databases. `GET /leads` reads the `v_campaign_contact` view, so new lead tables must be added to it.
- `frontend/docs/analysis.md` is a dated proposal, not a description of current behavior.
