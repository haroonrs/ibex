# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this folder is

The AGFinTax "Growth Suite" (Ibex): two projects in one git repository, each building one image.

- `web`: the Next.js frontend (ibex-web). Its own CLAUDE.md and `AGENTS.md` apply: it uses Next.js 16, which differs from older versions, so check `node_modules/next/dist/docs/` before writing Next code.
- `api`: every backend in one FastAPI app (ibex-api). The five former services are modules under `api/ibex_api/modules/`, each still its own FastAPI app, mounted by `api/ibex_api/main.py` under the prefix the frontend already used for it. A change that crosses a contract can be one commit here.

Each module folder keeps its old README (and `ad_studio`, `crm_zoho` their CLAUDE.md) for module details. Their run commands, ports and per-service `.env` predate the merge: use the commands below instead.

## Modules

| Module (`api/ibex_api/modules/`) | Role | Prefix | Was |
|---|---|---|---|
| `lead_hub` | Lead Hub: the only module that uses Postgres (AWS RDS or Supabase, picked by `LEAD_HUB_DATABASE`) | `/hub` | leadhub-export |
| `lead_finder` | Lead Finder: discovery and enrichment | `/lead` | leadscraping-backend |
| `crm_zoho` | Zoho CRM Contacts, Campaigns lists and emails | `/zoho` | zoho-export-backend |
| `crm_bitrix` | Reads Bitrix24 leads | `/bitrix` | bitrix-export-backend |
| `ad_studio` | Ad copy, flyers, social posting, paid campaigns (OpenAI) | `/ad` | ad-generator-baseline |
| `apollo` | Apollo.io: people search, email reveal (credits), saved contacts | `/apollo` | (new) |

- `IBEX_MODULES` (comma-separated keys) picks the modules to load; unset loads all. A module left out is never imported.
- `GET /health` lists each module's state. A module whose startup fails (for example Zoho without credentials) shows `failed to start`; the others keep running.
- The frontend reaches a module at `API_BASE_URL` + prefix. Its per-module variables (`AD_GENERATOR_BACKEND_URL` → `BACKEND_BASE_URL`, `LEAD_SOURCE_BACKEND_URL`, `ZOHO_INTEGRATION_BACKEND_URL`, `BITRIX_EXPORT_BACKEND_URL`, `LEAD_HUB_BACKEND_URL`) still override it when set.
- Module code imports its own packages absolutely (`from ibex_api.modules.lead_finder.tools import ...`). Ad Studio and Lead Finder both have `agents`, `backend` and `tools` packages, so never import a bare top-level name.
- Lead Finder, Bitrix and Apollo reach the Lead Hub over HTTP through `LEAD_HUB_API_URL`, now pointed at this same process (`http://localhost:8000/hub`). Their endpoints are sync, so the self-call runs on a worker thread.

## Commands

```powershell
# web (no tests; lint and build are the checks)
npm install; npm run dev
npm run lint
npm run build

# api (Python 3.12, uv; one .env in api/, from api/.env.example)
uv sync
uv run uvicorn ibex_api.main:app --reload --port 8000
uv run python -m pytest
uv run python -m pytest tests/lead_hub/test_app.py::test_get_leads_queries_view_with_dates
docker compose up --build        # api plus its SearXNG sidecar
```

Tests live in `api/tests/<module>/`. Windows Smart App Control can block `.venv\Scripts\python.exe` ("An Application Control policy has blocked this file"): run the module through `uv run python -m ...`, or `.\run.ps1 -m ...`, which calls the base interpreter.

## How data flows

```
Lead Finder (/lead) ── /webScrapingLeads ──┐
Apollo.io (/apollo) ── /apolloLeads ───────┤
Bitrix24 Export (/bitrix) ── /bitrixLeads ─┼─> Lead Hub (/hub, Postgres)
Upload (CSV, browser only) ── /fileUploadLeads ┘        │ GET /leads, shown on the Lead Hub page
                                                        v
                         Zoho (/zoho): CRM Contacts ─> Campaigns lists ─> email campaigns
```

- **A person approves every lead.** Nothing reaches the Lead Hub or Zoho until someone ticks and confirms it. The frontend sends `persist_to_database: false` on sourcing runs because Lead Finder's default is to send automatically.
- **Sources go through their own module**, which posts to the Lead Hub. Two deliberate exceptions: Upload has no module and posts straight to the Lead Hub, and the Lead Hub page calls the Zoho module to sync Contacts. Otherwise, never point one module at another's.
- The Lead Hub accepts at most 1000 records per request, all-or-nothing, and upserts (web scraping and uploads by email, Bitrix by lead ID). Callers batch to that limit. It keeps each original record in `raw_payload`.
- The Lead Hub has no endpoint to record a Zoho sync, so `zoho_sync_status` doesn't change after one.
- `/zoomWebinarLeads` exists in the Lead Hub, but the frontend's Zoom import module is not built yet.

## Frontend and backend contracts

- The browser only calls `/api/{ad,lead,zoho,bitrix,hub}/*`. Each `web/src/app/api/<module>/[...path]/route.ts` forwards **only allow-listed endpoints**, each with a timeout. A new backend endpoint returns "Unknown endpoint" until it is added there.
- `proxyJson` (`web/src/lib/server/proxy.ts`) normally returns HTTP 200 with `{ok: true, data}` or `{ok: false, error}`, after keep-alive whitespace. Check `ok`, not the status; client code uses `callApi` in `src/lib/backend-result.ts`.
- No code is shared between `web` and `api`. Contracts are documented in `web/README.md`, and some values (list prices, limits, ad countries) are mirrored by hand. When changing a request or response, update the module, the proxy, the page and the docs together. `api/ibex_api/modules/lead_hub/samples/` is checked by its tests and must match the API.
- Only the Bitrix module has its own (optional) API key. The others have no caller authentication and rely on the frontend's SSO and a private network.

## Things that are easy to break

- **Calls that affect real people or money:** revealing Apollo emails (`/apollo/people/enrich` spends credits), sending Zoho campaigns, writing to or deleting from Zoho, social posting, and activating or re-budgeting ad campaigns. Don't call these against live accounts without explicit approval. Ad campaigns are always created as drafts (`PAUSED`/`DRAFT`); activation is a separate call gated by `CAMPAIGN_EXECUTION_PASSWORD`.
- **One worker only.** Lead Finder keeps sourcing jobs in process memory (polls must reach the instance that started the job), and Bitrix rotates its refresh token on every refresh, writing the new one to `.env` (or Secrets Manager when `BITRIX_TOKEN_SECRET_ID` is set). Run one replica with one worker, and never run the Bitrix CLI and the API at once on the same credentials. Merging means any restart now restarts Lead Finder too.
- **Zoho allows 10 token refreshes per 10 minutes:** keep the one shared client per process.
- **Lead Hub database switch:** `LEAD_HUB_DATABASE=aws|supabase` picks the one database every Lead Hub read and write uses; switching copies nothing. A schema migration must be run on each database in use.
- **Lead Hub schema changes:** update `api/migrations/lead_hub/rds_lead_schema.sql` and add a numbered file beside it (latest: `002_apollo_leads.sql`), which is run by hand on existing databases. `GET /leads` reads the `v_campaign_contact` view, so new lead tables must be added to it.
- `web/docs/analysis.md` is a dated proposal, not a description of current behavior.
