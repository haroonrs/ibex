# Frontend — AGFinTax Growth Suite

Next.js (App Router, TypeScript, Tailwind CSS 4) frontend for the Growth Suite,
styled after agfintax.com (light theme, navy `#03045E`, orange `#FA5F11`,
Montserrat/Roboto). It replaced the earlier Streamlit app. It holds no business
logic and no secrets: each module calls **its own backend** through a
server-side proxy. No backend changes are needed.

Field, score and status definitions for answering client questions:
[docs/glossary.md](docs/glossary.md).

With one ibex-api, set only `API_BASE_URL` (e.g. `http://localhost:8000`); each module adds its prefix. The other variables override it per module.

| Module | Page | Backend | Backend URL env |
|---|---|---|---|
| Ad generator | `src/app/ad-generator` | ibex-api `/ad` (was ad-generator-backend) | `AD_GENERATOR_BACKEND_URL` → `BACKEND_BASE_URL` → `API_BASE_URL`/ad |
| Lead source | `src/app/lead-source` | ibex-api `/lead` (was leadscraping-backend) | `LEAD_SOURCE_BACKEND_URL` → `BACKEND_URL` → `API_BASE_URL`/lead → `src/config/lead-source.json` |
| Zoho Campaigns Sync | `src/app/zoho-integration` | ibex-api `/zoho` (was zohoexport) | `ZOHO_INTEGRATION_BACKEND_URL` → `API_BASE_URL`/zoho |
| Bitrix24 Export | `src/app/bitrix-export` | ibex-api `/bitrix` (was bitrixexport; exports to the Lead Hub) | `BITRIX_EXPORT_BACKEND_URL` → `API_BASE_URL`/bitrix (+ `BITRIX_EXPORT_API_KEY`) |
| Lead Hub | `src/app/lead-hub` | ibex-api `/hub` (Postgres) (+ `/zoho` to sync) | `LEAD_HUB_BACKEND_URL` → `API_BASE_URL`/hub |
| Apollo.io | `src/app/apollo` | ibex-api `/apollo` | `APOLLO_BACKEND_URL` → `API_BASE_URL`/apollo |
| Upload | `src/app/upload` | none (CSV parsed in the browser); pushes to the Lead Hub | `LEAD_HUB_BACKEND_URL` → `API_BASE_URL`/hub |

## Run locally

```bash
cp .env.example .env   # point at your backends
npm install
npm run dev            # http://localhost:3000
```

Locally both existing backends default to port 8000, so run one on another
port; the examples assume lead-source on `8001`, zoho-integration on `8002`, bitrix-export on `8003` and the Lead Hub (`leadhubexport`) on `8004`. The browser never calls the
backends directly, so they need no CORS setup.

Production build: `npm run build && npm start`. Lint: `npm run lint`.

## How it's put together

- `src/app/ad-generator`, `src/app/lead-source`, `src/app/zoho-integration`, `src/app/bitrix-export`, `src/app/upload`, `src/app/lead-hub` — the module pages. Each
  `page.tsx` is a server component that reads env/config and renders the
  client component next to it.
- `src/app/api/{ad,lead,zoho,bitrix,hub}/[...path]` — server-side
  proxies to each module's own backend. Only allow-listed endpoints pass
  through. Long calls stream keep-alive whitespace so a load balancer's idle
  timeout doesn't drop them (synchronous Lead source runs can take up to 20
  minutes; the page itself now starts a background job and polls it).
- `src/lib/server/lead-config.ts` + `src/config/lead-source.json` — Lead
  source UI config (industries, states, roles, provider labels, slider
  limits). Add options in the JSON, not in code. `STREAMLIT_CONFIG_S3_URI` /
  `STREAMLIT_CONFIG_FILE` optionally override it (names kept from the
  Streamlit app so deployments carry over).
- `src/auth.ts`, `src/proxy.ts`, `src/app/login` — Microsoft sign-in (see
  below).
- `src/components/sidebar.tsx` — the left menu; its entries come from `MODULES` in `src/lib/modules.ts`.
- `src/app/globals.css` — brand palette (`@theme`).

## Docker

```bash
docker compose up --build   # http://localhost:3000
```

Defaults point at the backends' published host ports: Ad generator
`http://host.docker.internal:8000`, Lead source `http://host.docker.internal:8001`,
Zoho integration `http://host.docker.internal:8002`.

## Deploying to AWS

ECS Fargate behind an ALB: build and push the image to ECR, then
`aws ecs update-service ... --force-new-deployment`. Set the env vars from
`.env.example` on the task definition (at least `BACKEND_BASE_URL`,
`LEAD_SOURCE_BACKEND_URL` and `ZOHO_INTEGRATION_BACKEND_URL`).

Target group settings:
- Container port is **3000**.
- ALB health check path is **`/api/health`**. It is the one app route that
  stays public when sign-in is on.
- WebSocket support is no longer needed, but the ALB idle timeout must stay
  above 15 s (the keep-alive interval); the default 60 s is fine.

## Microsoft sign-in (SSO)

Staff sign in with their Microsoft work account (Azure Entra ID) through
Auth.js v5. It is **off until `AUTH_ENABLED=true`**, so the app runs as before
until the Azure details exist.

When on, every page and every `/api/*` backend call needs a signed-in user
(`src/proxy.ts`): pages redirect to `/login`, API calls get a 401 in the usual
`{ ok: false, error }` shape. Only `/login`, `/api/auth/*` (the sign-in flow),
`/api/health` and static assets stay public. Sessions are a signed cookie (no
database) and last 8 hours. If SSO is on but any `AUTH_*` value is missing,
the app refuses every request (503) rather than run unprotected.

**1. Azure (an Entra ID admin does this):**

- App registration, single tenant, with a **Web** redirect URI of
  `https://<app-domain>/api/auth/callback/microsoft-entra-id` (add
  `http://localhost:3000/api/auth/callback/microsoft-entra-id` for local runs).
  Azure only accepts `https://` here, apart from localhost.
- Delegated Microsoft Graph permissions `openid`, `profile`, `email`, with
  admin consent. A client secret.
- Enterprise applications → the app → Properties → **Assignment required =
  Yes**, then assign the users or groups who may sign in. This is the access
  list; the app itself lets in anyone from the tenant that Azure lets through.

**2. App env** (`.env` locally; ECS task definition in AWS, with the two
secrets in Secrets Manager):

| Variable | Value |
|---|---|
| `AUTH_ENABLED` | `true` |
| `AUTH_SECRET` | `openssl rand -base64 32` (any long random string; changing it signs everyone out) |
| `AUTH_MICROSOFT_ENTRA_ID_ID` | Application (client) ID |
| `AUTH_MICROSOFT_ENTRA_ID_TENANT_ID` | Directory (tenant) ID. Required: sign-in is pinned to this tenant |
| `AUTH_MICROSOFT_ENTRA_ID_SECRET` | Client secret **value** (not its ID) |

**3. AWS, before turning it on:** the site must be served over HTTPS on its
own domain (an ALB HTTPS listener with an ACM certificate), and the target
group health check must be `/api/health`; any other path redirects to
`/login` and the task would be marked unhealthy.

Users removed in Azure keep their session until it expires (up to 8 hours).

## Zoho Campaigns Sync: backend contract

The "Zoho Campaigns Sync" page (`src/app/zoho-integration`) talks to the
`zohoexport` backend (`uv run uvicorn zohoexport.api:app --port 8002` in that
project; its own default port is 8000). It reads the Leads and Contacts
created in Zoho CRM in a date range (the Lead Hub's "Sync selected" writes
Contacts there) and adds the ticked emails to a Zoho Campaigns list. The
proxy allow-lists these endpoints:

| Endpoint | Request | Response |
|---|---|---|
| `GET /zoho/crm/v8/Leads` | `?created_from=YYYY-MM-DD&created_to=YYYY-MM-DD` (inclusive, `CRM_TIMEZONE`) | `{"data": [...], "info": {"count", "more_records"}}`; each record has `id`, `Module` (`Leads`/`Contacts`), `Full_Name`, `First_Name`, `Last_Name`, `Email`, `Phone`, `Mobile`, `Company`, `City`, `Lead_Source`, `Created_Time`, ... |
| `GET /zoho/lists` | none | `[{"list_id", "list_name"}, ...]` Zoho Campaigns lists |
| `POST /zoho/lists/members` | `{"emails": [...], "list_key": "..."}` or `{"emails": [...], "list_name": "New list"}` (a missing list is created) | `{"list_key", "list_name", "results": [{"email", "status", "error"}], "total", "succeeded", "failed"}`. At most 200 emails per request |
| `POST /zoho/lists` | `{"list_name", "emails": [...], "description"?}` (at least one email; name must be new) | `{"list_key", "list_name", "message"}` |
| `GET /zoho/campaigns` | `?range=20` | `[{"campaign_key", "campaign_name", "campaign_status", "created_date_string", "sent_date_string", ...}]` |
| `POST /zoho/campaigns` | `{"campaign_name", "subject", "from_email", "from_name"?, "list_keys": [...], "content_url"}` (public http(s) HTML) | `{"campaign_key", "message"}`; a **draft** |
| `POST /zoho/campaigns/{campaign_key}/clone` | `{"campaign_name", "subject", "from_name"?, "from_email"?, "reply_to"?}` (empty = the original's) | Zoho's response `{"campaign_status", "details"}`; a new **draft** with the original's content and lists. The page reads the new key from `details` or, failing that, finds the new campaign by its (required unique) name |
| `POST /zoho/campaigns/{campaign_key}/send` | `{}` (send now) | Zoho's response. Emails real people |
| `POST /zoho/crm/contacts` | `{"records": [{"email", "first_name", "last_name", "Phone", ...}]}` | `{"results": [...], "total", "succeeded", "failed"}`; Contacts upserted on Email. Used by the Lead Hub page |

The page sends the ticked emails (records without an email are skipped) in
batches of 200 and sums the results. "Add to list" calls `POST /zoho/lists/members`
with the chosen `list_key`; with "Create a new list" ticked, "Create list and add
contacts" first calls `POST /zoho/lists` (the name plus one ticked email, since
Zoho can't create an empty list), then `POST /zoho/lists/members` with the new
`list_key`/`list_name` and all ticked emails. Invalid dates return 422. Errors: a
non-2xx status with FastAPI-style `{"detail": "..."}` is shown to the user.

## Bitrix export: backend contract

The "Bitrix24 Export" page (`src/app/bitrix-export`) reads leads from Bitrix24
through the `bitrixexport` backend (`uv run uvicorn bitrixexport.api:app --port 8003`
in `bitrixexport`) and exports the ones a person approves to the Lead Hub through
the same backend, which posts them to the Lead Hub's `/bitrixLeads`. The
`/api/bitrix` proxy allow-lists two endpoints and sends `BITRIX_EXPORT_API_KEY`
as `X-API-Key` when set:

| Endpoint | Request | Response |
|---|---|---|
| `GET /getBitrixLeads` | `?date_from=YYYY-MM-DD&date_to=YYYY-MM-DD&contact_details=true` (dates inclusive) | `{"count", "categories": {"AI call": 71, ...}, "items": [{"id", "createdTime", "category", "category_type", "contact": {"email", "first_name", "last_name", "phone"}, ...}]}` |
| `POST /exportToLeadHub` | `{"leads": [lead, ...]}`, leads exactly as `/getBitrixLeads` returned them | `{"sent", "items": [{"lead_id", "bitrix_lead_id"}]}`; 503 if the backend's `LEAD_HUB_API_URL` is unset, 502 if the Lead Hub rejects them |

Every lead has a `category` (web form name, "Inbound call", "Outbound call",
"AI call", source name, ...), which the page offers as a filter.
`contact_details=true` makes the backend find each lead's email and name wherever
its form stored them (standard lead fields, custom fields labelled "Email",
"First Name", ..., or the linked CRM contact). Leads without an email or phone
are shown but start unchecked. Nothing is sent to the Lead Hub until someone
clicks "Export to Lead Hub" (selected) or "Export all" (the shown category) and
confirms; exporting a lead again updates it in the Lead Hub.

## Apollo.io: backend contract

The "Apollo.io" page (`src/app/apollo`) talks to ibex-api's `/apollo` module
(`APOLLO_BACKEND_URL`, else `API_BASE_URL`/apollo). The module holds `APOLLO_API_KEY`;
the browser never sees it. The `/api/apollo` proxy allow-lists:

| Endpoint | Request | Response |
|---|---|---|
| `GET /config` | | `{"seniorities", "max_enrich_per_request", "max_per_page", "configured", "lead_hub_configured"}` |
| `POST /people/search` | `{"titles", "seniorities", "person_locations", "organization_locations", "employee_ranges": ["11,50"], "domains", "keywords", "page", "per_page"}` (at least one filter) | `{"people": [{"apollo_person_id", "first_name", "last_name", "job_title", "company_name", "has_email", "has_location"}], "page", "per_page", "total_entries", "total_pages"}`. Free; no emails, last names obscured |
| `POST /people/enrich` | `{"person_ids": [...]}` (at most `max_enrich_per_request`) | `{"items": [lead], "not_found": [ids], "credits_consumed", "error"}`. **Spends Apollo credits**, about 1 per matched person; `error` is set if Apollo failed part-way (the leads already paid for are still returned) |
| `GET /lists` | | `{"items": [{"id", "name", "count"}]}`, contact lists only |
| `POST /contacts/search` | `{"list_ids", "keywords", "page", "per_page"}` | `{"items": [lead], "page", "per_page", "total_entries", "total_pages"}`. Free |
| `POST /export-to-lead-hub` | `{"leads": [lead, ...]}`, leads as the two calls above return them | `{"sent", "items": [{"lead_id", "email"}]}`; 422 if a lead has no email, 503 without `LEAD_HUB_API_URL`, 502 if the Lead Hub rejects them |

A lead is `{"origin": "search" | "saved_contact", "apollo_person_id", "apollo_contact_id",
"first_name", "last_name", "email", "email_status", "phone", "job_title", "seniority",
"linkedin_url", "company_name", "company_domain", "industry", "city", "state",
"country", "location", "apollo_lists", "apollo": {Apollo's own object}}`.

The page has two tabs. **Search Apollo** searches for free; the person ticks people
(across pages) and clicks "Reveal emails", which asks for confirmation with the credit
cost before calling `/people/enrich`. **Saved contacts** loads the account's lists when
the tab first opens and pages through its contacts. Both show leads for review; leads
without an email start unticked and can't be exported. Phone numbers are not revealed
for searched people (8 extra credits each and a webhook); saved contacts keep theirs.

## Lead Hub: backend contract

The Lead Hub (AWS RDS) is served by the `leadhubexport` backend
(`uv run uvicorn leadhubexport.app:app --port 8004` in that project). Every lead
source lands its leads there, but only the leads a person approves, and always
through the source's own backend (which is configured with `LEAD_HUB_API_URL`):

- Lead Finder: a run starts with `POST /v2/sourcing-jobs` (same body as
  `/v2/run-sourcing-campaign`, → `{job_id}`), and the page polls
  `GET /v2/sourcing-jobs/{job_id}` every 2 s for the stage, live counts, leads
  so far and usage (tokens, search calls, estimated cost) until `result` arrives.
  A run in progress keeps being watched while the person is on other pages.
  The pre-run time/cost estimate (`src/app/lead-source/estimate.ts`) mirrors the
  backend's list prices by hand and is calibrated by this browser's past runs.
- Lead Finder: "Also search Google Places (paid)" is off by default. Ticked, the
  run adds `google_places` to `discovery.providers` and sends
  `discovery.google_max_requests` (the spending limit, 10 to 100 requests; the
  backend's `GOOGLE_PLACES_MAX_REQUESTS_PER_RUN` is the ceiling and the backend
  needs `GOOGLE_PLACES_API_KEY`). The estimate adds about
  `requests_per_search_area` requests per city and kind of business × `cost_per_request`
  (both in `src/config/lead-source.json`, `run_controls.google_places`, mirrored by
  hand from the backend). The run summary reports `usage.google_places_requests`
  and `discovery_metrics.stopped_by_limit`.
- Lead Finder: runs are not saved automatically (`persist_to_database: false`);
  "Export to Lead Hub" sends the selected leads to the Lead source backend's
  `POST /export-to-lead-hub` (`{campaign, run_summary, leads}` from the run's
  response → `{sent, message}`), which posts them to the Lead Hub's `/webScrapingLeads`.
- Bitrix24 Export: its backend's `POST /exportToLeadHub` (above) posts them to
  the Lead Hub's `/bitrixLeads`.
- Apollo.io: the module's `POST /export-to-lead-hub` (above) posts them to the
  Lead Hub's `/apolloLeads`.
- Upload: the one source without a backend. The page reads a CSV from the
  person's computer in the browser, matches its columns to the template (first
  name, last name, email, phone, address lines 1 and 2, city, state, country,
  zip code, plus optional company and job title), and posts the ticked rows to
  the Lead Hub's `POST /fileUploadLeads` through the `/api/hub` proxy, in batches
  of at most 1000. The Lead Hub requires an email on every record, so rows
  without a valid email are never sent ("Push all" skips them); rows repeating
  an earlier email in the file start unchecked (sending one updates the same lead).

The Lead Hub page (`src/app/lead-hub`) only reads from it, and shows which database the Lead Hub uses (`GET /database` → `{database: "aws" | "supabase", schema, reachable, error}`; the API's `LEAD_HUB_DATABASE` picks it). The `/api/hub` proxy
allow-lists these endpoints, and answers "not connected" until `LEAD_HUB_BACKEND_URL`
is set:

| Endpoint | Request | Response |
|---|---|---|
| `GET /leads` | `?from=YYYY-MM-DD&to=YYYY-MM-DD` (both required, inclusive, by when the lead landed, UTC) | `[{"source_code", "lead_id", "email", "first_name", "last_name", "phone", "company", "job_title", "city", "country", "zoho_sync_status", "zoho_contact_id", "ingested_at"}, ...]`, newest first |
| `POST /fileUploadLeads` | `{"file_name", "uploaded_by", "records": [{"first_name", "last_name", "email", "phone", "address_line1", "address_line2", "city", "state", "country", "zip_code", "company_name", "job_title", "row_number", "extra_fields": {"<file column>": "<value>"}}, ...]}` (1–1000 records; `email` required, lower-cased; other fields may be `null`) | `201`, `{"upload_id", "row_count", "lead_ids": [...]}` |

`uploaded_by` is set by the proxy from the signed-in user (SSO, else the ALB's
claims; `DEV_USER_EMAIL` locally), never by the browser. The Lead Hub writes
one `file_upload_batch` row per request and upserts each record into
`file_upload_lead` by email under the `FILE_UPLOAD` source; the whole record is
kept as its raw payload. If any record is invalid it answers 422 and writes
nothing. The tables come from leadhubexport's
`migrations/001_file_upload_leads.sql`.

`source_code` is `WEB_SCRAPING` (Lead Finder), `BITRIX24`, `ZOOM_WEBINAR` or `FILE_UPLOAD` (Upload); the
page filters by it. `zoho_sync_status` is e.g. `pending` or `synced`; leads already
`synced` start unchecked.

The page syncs the ticked leads (those with an email) to Zoho CRM as Contacts
through the Zoho module's `POST /zoho/crm/contacts` (above), so the Zoho backend
must be running too. The Lead Hub has no endpoint to record
a sync yet, so `zoho_sync_status` doesn't change after a sync; the page marks
leads synced in this tab.

## Adding a module

1. Add `<MODULE>_BACKEND_URL` to `.env.example`.
2. Add a proxy route under `src/app/api/` and a page under `src/app/`.
3. Add it to `MODULES` in `src/lib/modules.ts` (sidebar and Growth Hub cards).
