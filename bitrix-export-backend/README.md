# bitrixexport

Export Bitrix24 CRM leads as JSON, filtered by web-form name and date. Usable as a Python SDK, an HTTP API, or a CLI.

## Setup

1. In Bitrix24, register a local application (or use your Marketplace app) with the `crm` scope and obtain its client ID, client secret and a refresh token.
2. Copy `.env.example` to `.env` and fill in:

| Variable | Required | Notes |
|---|---|---|
| `BITRIX_CLIENT_ID` | yes | OAuth client ID |
| `BITRIX_CLIENT_SECRET` | yes | OAuth client secret |
| `BITRIX_REFRESH_TOKEN` | yes | **Rewritten automatically** after every refresh |
| `BITRIX_CLIENT_ENDPOINT` | recommended | REST base, e.g. `https://agfintax.bitrix24.in/rest/`. If empty, taken from the token response |
| `BITRIX_TOKEN_SECRET_ID` | on AWS | Secrets Manager secret (JSON key `BITRIX_REFRESH_TOKEN`). If set, the refresh token is read from and saved there instead of `.env`; needs `GetSecretValue` + `PutSecretValue` |
| `BITRIX_OAUTH_URL` | no | Token refresh URL. Empty → `https://oauth.bitrix.info/oauth/token/` |
| `EXPORT_API_KEY` | no | If set, HTTP callers must send it as `X-API-Key` |
| `CORS_ORIGINS` | for browsers | Comma-separated front-end origins allowed to call the API, or `*` |
| `BITRIX_ENV_FILE` | no | Path to the .env file (default: nearest `.env`) |
| `BITRIX_DATE_FROM` | no | Default `date_from` (YYYY-MM-DD) |
| `BITRIX_DATE_TO` | no | Default `date_to` (YYYY-MM-DD, inclusive) |
| `LEAD_HUB_API_URL` | for `/exportToLeadHub` | Lead Hub API base URL, e.g. `http://localhost:8002` |
| `LEAD_HUB_TIMEOUT_SECONDS` | no | Lead Hub request timeout (default 60) |

The date defaults are re-read from `.env` on every request, so changing them doesn't need a restart. A query parameter (or CLI flag) overrides its `.env` value; `date` overrides both range values. Leave a value empty for no filter.

### How auth works

Before the first REST call, the client sends `GET https://oauth.bitrix.info/oauth/token/?grant_type=refresh_token&client_id=…&client_secret=…&refresh_token=…` to get an access token (valid 1 hour). Leads are then fetched with `POST <BITRIX_CLIENT_ENDPOINT>/crm.item.list` (`entityTypeId: 1`), with the access token in the JSON body as `auth`. The access token is reused until it expires or Bitrix returns `expired_token`, then refreshed and the call retried.

Bitrix issues a **new refresh token on every refresh and invalidates the old one**; the new value is written back to `.env`. Consequences:

- The `.env` file must be writable by the process.
- Run the API with a **single worker** (`uvicorn` default), and don't run the CLI and API at the same time with the same `.env`. Two processes refreshing in parallel will leave one with a revoked token (`invalid_grant`).
- If the refresh token is lost or invalidated, obtain a new one and put it in `.env`.

## HTTP API

```powershell
uv run uvicorn bitrixexport.api:app --reload      # http://127.0.0.1:8000, docs at /docs
```

Typical front-end flow: call `/getBitrixLeads` with a date range; every lead comes back with a `category` (web form name, Inbound call, Outbound call, AI call, ...) to group or filter on in the UI. `/forms` lists the web forms if you need them separately.

### `GET /forms`

Active CRM web forms, sorted by name (from `crm.webform.list`).

```json
{"count": 5, "items": [{"id": 9, "name": "Contact", "active": true, "is_callback": false}, ...]}
```

| Param | Default | Notes |
|---|---|---|
| `include_inactive` | `false` | Include deactivated forms |
| `include_callback` | `false` | Include auto-created phone callback forms |

### `GET /getBitrixLeads`

```
GET /getBitrixLeads?date_from=2026-09-01&date_to=2026-09-30
```

Sample request/response JSON (fabricated data, generated from the real handler) is in [docs/api-samples/](docs/api-samples/): the default call, `contact_details=true`, and error responses.

| Param | Default | Notes |
|---|---|---|
| `date_from` / `date_to` | `BITRIX_DATE_FROM` / `BITRIX_DATE_TO` | Inclusive date range, YYYY-MM-DD |
| `date` | – | Single day; overrides the range |
| `date_field` | `createdTime` | `createdTime`, `updatedTime`, `movedTime` |
| `select` | see below | Comma-separated `crm.item.list` fields, or `*` for all |
| `limit` | – | Max records |
| `contact_details` | `false` | Add `contact: {email, first_name, last_name, phone}` to each lead (see below) |

Response:

```json
{"entity": "lead", "form": null, "filter": {">=createdTime": "2026-09-01T00:00:00", "<createdTime": "2026-10-01T00:00:00"},
 "count": 1652,
 "categories": {"Call": 915, "Website": 238, "AI call": 141, "E-Mail": 140, "Outbound call": 121, "Inbound call": 59, "Contact": 20, ...},
 "items": [{"id": 33055, "title": "Complete CRM form \"Contact\"", ..., "category": "Contact", "category_type": "web_form"}, ...]}
```

Each lead's `category` / `category_type`, decided in this order:

| `category` | `category_type` | When |
|---|---|---|
| Web form name, e.g. `Contact` | `web_form` | Lead has a `webformId` |
| `AI call` | `ai_call` | Source is AI CALLING |
| `Outbound call` | `outbound_call` | Source is Call and the title contains "Outgoing call" |
| `Inbound call` | `inbound_call` | Source is Call and the title contains "Incoming call" |
| `Call` | `call` | Source is Call with no direction recorded (e.g. call-campaign leads) |
| Source name, e.g. `Website`, `E-Mail`, `Other` | `source` | Anything else, named from the portal's source list |

With `contact_details=true`, each value is taken from the first place that has it: the lead's standard fields (`name`, `lastName`, `email`, `phone`); lead custom fields labelled exactly "Email", "Email Address", "First Name", "Last Name", "Name", "Contact", "Phone", ... (e.g. the Newsletters form); then the CRM contact linked by `contactId` (e.g. the Contact form). With no last name, a full name is split on its last space, and a single word becomes the last name (Zoho CRM requires one). The CLI flag is `--contact-details`.

Default `select`: `id, title, name, lastName, stageId, sourceId, sourceDescription, webformId, assignedById, opportunity, isManualOpportunity, createdTime`. Field names are camelCase, as returned by `crm.item.list`.

### `POST /exportToLeadHub`

Sends leads a person has reviewed to the Lead Hub (`leadhubexport`) through its `POST /bitrixLeads`; this service never writes to the database. The body is `{"leads": [...]}` with leads as `/getBitrixLeads` returns them (best with `contact_details=true`). Each lead is sent with its own fields (the Lead Hub keeps the body as `raw_payload`); `name`, `lastName`, `email` and `phone` fall back to `contact`, and empty strings become `null`. Requests are batched at 1,000 leads.

```json
{"sent": 2, "items": [{"lead_id": 2001, "bitrix_lead_id": 33055}, {"lead_id": 2002, "bitrix_lead_id": 33021}]}
```

503 if `LEAD_HUB_API_URL` is not set; 502 if the Lead Hub is unreachable or rejects the leads (its error is in `detail`); 422 for an empty `leads` list. Samples: `docs/api-samples/exportToLeadHub.*.json`.

### Calling from a browser

Set `CORS_ORIGINS` in `.env` to the front end's origin(s). If `EXPORT_API_KEY` is set, send it as the `X-API-Key` header.

```js
const api = "http://127.0.0.1:8000";
const headers = { "X-API-Key": "<key>" };
const qs = new URLSearchParams({ date_from: "2026-09-01", date_to: "2026-09-30" });
const { categories, items } = await (await fetch(`${api}/getBitrixLeads?${qs}`, { headers })).json();
const webFormLeads = items.filter((l) => l.category_type === "web_form");
```

Errors: 401 bad/missing API key; 422 invalid params; 502 with `{"detail": {"bitrix_error" | "oauth_error": ..., "description": ...}}` when Bitrix or the token refresh fails.

## SDK

```python
from bitrixexport import client_from_env, export_leads

with client_from_env() as client:  # reads .env
    data = export_leads(client, date_from="2026-09-01", date_to="2026-09-30")  # each lead has "category"
```

## CLI

```powershell
uv run bitrixexport --date-from 2026-09-01 --date-to 2026-09-30 > leads.json   # all leads, with category
uv run bitrixexport --forms   # list CRM web forms (id, name)
uv run bitrixexport --token   # only generate an access token (tests auth)
```

## Tests

```powershell
uv run pytest
```
