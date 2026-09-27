# Zoho Export Service

Backend service that reads leads from AWS RDS PostgreSQL and lets a calling
application export all or selected records to Zoho CRM and a Zoho Campaigns
contact list. The Zoho clients are private implementation details. Calling
applications use `ZohoExportApp` or the three HTTP operations below.

## Frontend API

Start the service with `uv run zohoexport-api`. It listens on port `8000`; the
interactive OpenAPI reference is at `/docs`.

1. Fetch records for display in the UI:

	```http
	GET /records?start_date=2026-09-01&end_date=2026-09-30
	```

	Both dates are inclusive. The response is a JSON array of records containing
	`email`, `first_name`, and `last_name`.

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
	creates it. The response reports separate Lead, Contact, and Campaigns
	results for each email.

3. Populate the UI's list selector:

	```http
	GET /zoho/lists
	```

	The response contains every Campaigns list as `[{"list_id":"...","list_name":"..."}]`.

Export order is list resolution/creation, CRM Leads, CRM Contacts for
successfully created Leads, and finally Campaigns email addition for
successfully created Contacts. CRM requests are batched at 100 records and
Campaigns bulk-add requests at 10 email addresses. Zoho's list-creation API
requires at least one email, so when a list is new its first valid email is
added during list creation; the remaining eligible emails are added at the
final step.

There are no HTTP endpoints for the underlying Zoho Campaigns API. Browser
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
`ZohoCampaigns.contact.ALL,ZohoCRM.modules.leads.CREATE,ZohoCRM.modules.contacts.CREATE`,
then exchange that short-lived code at the OAuth token endpoint for the
long-lived refresh token.
Store the resulting value as `ZOHO_REFRESH_TOKEN`; the service refreshes its
access token automatically. Keep client credentials and tokens out of source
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

The root command `uv run zohoexport` starts the same API server. The
integration implementation and its tests originated in the sibling
`zohointegration` project; they are now bundled privately here, so this service
installs and runs without that sibling checkout.
