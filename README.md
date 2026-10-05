# Zoho Export Service

Backend service that reads leads from AWS RDS PostgreSQL and lets a calling
application export all or selected records to Zoho CRM Leads and a Zoho
Campaigns contact list. The Zoho clients are private implementation details. Calling
applications use `ZohoExportApp` or the three HTTP operations below.

## Frontend API

Start the service with `uv run zohoexport-api`. It listens on port `8000`; the
interactive OpenAPI reference is at `/docs`.

1. Fetch records for display in the UI:

	```http
	GET /records?start_date=2026-09-01&end_date=2026-09-30
	```

	Both dates are inclusive. The response is a JSON array of records containing
	`email`, `first_name`, and `last_name`. A range longer than
	`RECORDS_MAX_DAYS` (default 366) or matching more than `RECORDS_MAX_ROWS`
	(default 10000) rows is rejected with HTTP 422.

2. Export all fetched records or a user-selected subset by passing the chosen
	records and the selected Campaigns list in the request body:

	```http
	POST /zoho/export
	Content-Type: application/json

	{"list_key":"campaigns-list-key","list_name":"Existing list","records":[{"email":"ada@example.com","first_name":"Ada","last_name":"Lovelace"}]}
	```

	The JSON response contains a per-record result and `total`, `succeeded`, and
	`failed` counts. The request body is the selection boundary; the backend
	does not export records from the first call automatically. If `list_key` is
	omitted, `list_name` is required; the service reuses a matching list or
	creates it. The response reports separate `lead` and `campaigns` results for
	each email. At most `EXPORT_MAX_RECORDS` (default 200) records are accepted
	per request; larger selections must be sent in several requests.

3. Populate the UI's list selector:

	```http
	GET /zoho/lists
	```

	The response contains every Campaigns list as `[{"list_id":"...","list_name":"..."}]`.

4. Health check for load balancers and ECS: `GET /health` returns
	`{"status":"ok"}` without calling RDS or Zoho.

Zoho CRM requires `Last_Name`; when a record has none, the part of the email
before `@` is used instead. Export order is list lookup, CRM Leads upsert, and finally Campaigns email
addition for successfully upserted Leads. Leads are upserted with `Email` as
the duplicate check field, so exporting the same person again updates the
existing Lead instead of creating a duplicate; each lead result carries Zoho's
`action` (`insert` or `update`). No CRM Contacts are created. CRM requests are
batched at 100 records and Campaigns bulk-add requests at 10 email addresses.
If the selected list does not exist yet, it is created after the Leads upsert,
seeded with the first successfully upserted email (Zoho's list-creation API
requires at least one email); the remaining eligible emails are added at the
final step.

Zoho failures on `GET /zoho/lists` are returned as HTTP 502. There are no HTTP
endpoints for the underlying Zoho Campaigns API. Browser
origins are controlled by the comma-separated `CORS_ORIGINS` setting.

## Configuration

Copy `.env.example` to `.env` and provide RDS credentials plus Zoho OAuth
credentials. The same file configures both parts of the backend:

```dotenv
RDS_HOST=db.example.amazonaws.com
RDS_PORT=5432
RDS_DATABASE=leads
RDS_USER=app_user
RDS_PASSWORD=secret
RDS_SSLMODE=require
LEADS_TIMESTAMP_COLUMN=created_at
EXPORT_MAX_RECORDS=200
RECORDS_MAX_DAYS=366
RECORDS_MAX_ROWS=10000
# Optional default list key; requests can provide their selected list key/name.
ZOHO_LIST_KEY=your_campaigns_list_key
ZOHO_CLIENT_ID=...
ZOHO_CLIENT_SECRET=...
ZOHO_REFRESH_TOKEN=...
ZOHO_REGION=us
ZOHO_SOURCE=zohoexport
CORS_ORIGINS=http://localhost:3000,http://localhost:5173
```

Zoho settings also support `ZOHO_ACCESS_TOKEN` for short-lived local checks and
`ZOHO_ACCOUNTS_URL`, `ZOHO_CAMPAIGNS_URL`, and `ZOHO_CRM_API_URL` for custom
data-center endpoints.
Use a refresh token for unattended service operation. Do not commit `.env`.

To provision a refresh token, create a Self Client in the
[Zoho API Console](https://api-console.zoho.com), generate a grant code with
`ZohoCampaigns.contact.ALL,ZohoCRM.modules.leads.CREATE,ZohoCRM.modules.leads.WRITE`
(upsert needs both Leads scopes),
then exchange that short-lived code at the OAuth token endpoint for the
long-lived refresh token.
Store the resulting value as `ZOHO_REFRESH_TOKEN`; the service keeps one Zoho
client per process and refreshes its access token automatically, staying well
inside Zoho's limit of 10 token refreshes per 10 minutes. Settings are
validated at startup, so a missing RDS or Zoho value stops the process
immediately. Keep client credentials and tokens out of source
control.

The database query expects `leadsource.lead` with `email`, `first_name`,
`last_name`, and the timestamp column named by `LEADS_TIMESTAMP_COLUMN`. Date
filters cover `[start_date, end_date + 1 day)`, including all timestamps on
both selected calendar dates. The timestamp column is validated as a simple
SQL identifier before query construction.

## Run and Test

```sh
uv sync
uv run zohoexport-api
uv run pytest
```

The root command `uv run zohoexport` starts the same API server. The tests
need no `.env` or external services.

Build the container image (Python 3.14, runs as a non-root user, listens on
port 8000, no `.env` baked in; pass settings as environment variables):

```sh
docker build --platform linux/amd64 -t zoho-export-backend .
``` The
integration implementation and its tests originated in the sibling
`zohointegration` project; they are now bundled privately here, so this service
installs and runs without that sibling checkout.
