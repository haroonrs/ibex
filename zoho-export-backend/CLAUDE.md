# Zoho Export Service

## Purpose

This project is a backend that lets a UI write Contacts to Zoho CRM, read
Leads and Contacts back by created date, add emails to Zoho Campaigns mailing
lists, and create, send, or schedule email campaigns. It has no database
connection. Calling applications use the HTTP
API or the `ZohoExportApp` class. The bundled Zoho client under
`src/zohoexport/_zoho/` is an internal implementation detail; do not add
unrelated routes that bypass `ZohoExportApp`.

## Commands

```sh
uv sync
uv run pytest
uv run zohoexport-api        # or: uv run zohoexport
docker build --platform linux/amd64 -t zoho-export-backend .
```

Python 3.14 (`.python-version`, `requires-python = ">=3.14"`), managed with
`uv`. Day-to-day work happens on the `dev` branch; `main` tracks `origin/main`.

## Layout

```
src/zohoexport/
  __init__.py      exports ZohoExportApp; main() entry point
  api.py           FastAPI app (create_app, run_server on 0.0.0.0:8000)
  app.py           ZohoExportApp workflow
  config.py        AppSettings, ApiSettings
  _zoho/           private bundled Zoho client
    client.py      ZohoCampaignsClient (owns httpx pool, TokenManager, APIs)
    auth.py        OAuth refresh / grant-code exchange, optional token cache file
    http.py        Campaigns v1.1 transport (retries, 401 refresh, 429 error)
    crm.py         CRM v8 list, search, upsert (100 per upsert, 200 per page)
    lists.py       Campaigns lists (BULK_EMAIL_BATCH = 10)
    campaigns.py   Campaigns API (recent, create, details, send, schedule)
    config.py      ZohoSettings, region host tables
    models.py, exceptions.py
tests/             test_app.py (workflows, campaigns, HTTP), test_crm.py (CRM client)
```

## Architecture

- `app.py` defines `ZohoExportApp`, the application-level wrapper for CRM and
  Campaigns calls.
- `api.py` exposes the UI workflow routes `POST /zoho/crm/contacts`,
  `GET /zoho/crm/v8/Leads`, `GET /zoho/lists`, `POST /zoho/lists/members`,
  `GET|POST /zoho/campaigns`, `GET /zoho/campaigns/{key}`, and
  `POST /zoho/campaigns/{key}/send`, plus `GET /health`. CRM writes go only to
  Contacts; Leads are read-only here.
  It validates Zoho settings at startup (lifespan), maps `ZohoError` to HTTP
  502, and maps `ValueError` raised by `ZohoExportApp` to HTTP 422 (each route
  catches it explicitly).
- `ZohoExportApp` holds one shared Zoho client per process (lazily created
  under a lock); do not create a client per request (Zoho allows 10 token
  refreshes per 10 minutes).
- `config.py` loads service configuration from environment variables or `.env`
  (`EXPORT_MAX_RECORDS`, `CRM_TIMEZONE`, `ZOHO_LIST_KEY`, `ZOHO_SOURCE`,
  `CORS_ORIGINS`);
  `_zoho/config.py` owns Zoho OAuth and endpoint configuration (`ZOHO_` prefix).
- `_zoho/` contains private bundled Campaigns and CRM clients. Keep them
  private to the export service and route application workflows through
  `ZohoExportApp`.

## Contacts write (`ZohoExportApp.upsert_contacts`)

`_prepare_record(record, module="Contacts")` accepts UI keys (`email`,
`first_name`, `last_name`) or the capitalised keys returned by `get_leads`,
drops `READ_ONLY_KEYS` (`id`, `Module`, `Full_Name`, `Created_Time`,
`Modified_Time`) and `Company` (Contacts use the `Account_Name` lookup), renames
shared keys via `CONTACT_WRITE_FIELDS` (`City` → `Mailing_City`,
`Lead_Status` → `Contact_Status`, ...), and passes other keys through. Records
are upserted on `Email` in batches of 100 by `_upsert_contacts`; each result has
`email`, `status`, `error`, and `contact`.

## Lists and campaigns

- `add_to_list` de-duplicates emails, rejects invalid ones per email, resolves
  the list by `list_key`, then case-insensitive `list_name`, then
  `ZOHO_LIST_KEY`, and uses `_add_emails_to_list` to create a missing list
  from the first email (Zoho requires one) and add the rest in batches of 10.
- `create_campaign` validates required fields, a public `http(s)`
  `content_url` (Zoho fetches the HTML), and at least one list key, then
  creates a **draft**. It does not support Zoho topic management (`topicId`).
- `send_campaign` sends immediately, or schedules when `schedule_at` (naive
  local `YYYY-MM-DDTHH:MM`, 5-minute steps, future) is given, in `timezone` or
  `CRM_TIMEZONE`; it converts to Zoho's `mm/dd/yyyy` + 12-hour clock.
- Sending emails real recipients. Never call send, create, or write routes
  against the live Zoho org in tests or checks without the user's explicit
  approval; read routes are safe.

## Leads and Contacts read (`ZohoExportApp.get_leads`)

`GET /zoho/crm/v8/Leads` takes only the required `created_from` and
`created_to` (date or ISO datetime, inclusive; date-only and naive values use
`CRM_TIMEZONE`) and returns every Lead **and** Contact created in the range as
`{"data": [...], "info": {"count": n, "more_records": false}}`, sorted by
`Created_Time` descending. Each record has `id`, `Module` (`"Leads"` or
`"Contacts"`), and the `DEFAULT_LEAD_FIELDS` keys; callers cannot choose
fields. `LEAD_FIELD_SOURCES` / `CONTACT_FIELD_SOURCES` map output keys to each
module's API names (Contacts: `Account_Name` lookup → `Company`, `Mailing_*` →
address keys, `Contact_Status` → `Lead_Status`). The service runs a
`Created_Time:between` criteria against `<Module>/search` with
`per_page=CRM_MAX_PER_PAGE` (200, Zoho's maximum); Zoho caps a search at
`CRM_SEARCH_MAX_RECORDS` (2000), so when page 10 still reports
`more_records`, the range is halved recursively and results are de-duplicated
by `(Module, id)`. Zoho's 204 No Content becomes an empty `data` list. Input
errors raise `ValueError` → 422.

The upsert route forwards a Zoho v8 JSON body unchanged and preserves Zoho's
response.
CRM requests retry once after a 401 with a refreshed token; 429 raises
`ZohoRateLimitError`.

## Testing

Tests need no `.env` or network. Use `AppSettings(..., _env_file=None)` and
inject fakes: `ZohoExportApp(settings, zoho_client=FakeClient())` and
`create_app(service)` with FastAPI's `TestClient`; CRM client tests use
`httpx.MockTransport`. Add tests alongside behavior changes and keep
`uv run pytest` green.

## Rules

Never commit `.env` or credentials. Keep `.env.example`, `README.md`, and this
file in sync with settings and routes when they change.
