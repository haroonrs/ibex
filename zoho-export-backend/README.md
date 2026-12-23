# Zoho Export Service

Backend service that lets a UI write Contacts to Zoho CRM, read CRM records
back by date, add them to Zoho Campaigns mailing lists, and create and send
email campaigns. It has no database connection; everything is read from and
written to Zoho through its APIs.

## Frontend API

Start the service with `uv run zohoexport-api`. It listens on port `8000`; the
interactive OpenAPI reference is at `/docs`.

| Method | Path                               | Purpose                                         |
| ------ | ---------------------------------- | ----------------------------------------------- |
| POST   | `/zoho/crm/contacts`               | 1. Write (upsert) Contacts to CRM               |
| GET    | `/zoho/crm/v8/Leads`               | 2. Read Leads and Contacts created in a range   |
| GET    | `/zoho/lists`                      | 3. List Campaigns mailing lists                 |
| POST   | `/zoho/lists/members`              | 3. Add emails to a Campaigns list               |
| POST   | `/zoho/campaigns`                  | 4. Create a draft email campaign                |
| POST   | `/zoho/campaigns/{campaign_key}/send` | 5. Send a campaign now or schedule it        |
| GET    | `/zoho/campaigns`                  | List recent campaigns                           |
| GET    | `/zoho/campaigns/{campaign_key}`   | Campaign status, lists, and report metrics      |
| GET    | `/health`                          | Load balancer health check                      |

### Workflow

1. Write Contacts to Zoho CRM:

	```http
	POST /zoho/crm/contacts
	Content-Type: application/json

	{"records":[{"email":"ada@example.com","first_name":"Ada","last_name":"Lovelace","Phone":"+11234567890","City":"Dallas","Lead_Source":"Webinar"}]}
	```

	Response:

	```json
	{
	  "results": [
	    {
	      "email": "ada@example.com",
	      "status": "success",
	      "error": null,
	      "contact": {"status": "success", "action": "insert", "id": "...", "code": "SUCCESS", "message": "..."}
	    }
	  ],
	  "total": 1,
	  "succeeded": 1,
	  "failed": 0
	}
	```

	Contacts are upserted with `Email` as the duplicate check field, so writing
	the same person again updates the existing Contact (`action` is `insert` or
	`update`). Each record needs `email` (or `Email`); `first_name`/`First_Name`
	and `last_name`/`Last_Name` are optional, and a missing last name falls
	back to the part of the email before `@` (Zoho requires `Last_Name`).

	The same keys returned by step 2 are accepted, so a record read from CRM can
	be sent back unchanged: `Street`, `City`, `State`, `Zip_Code`, `Country`, and
	`Lead_Status` are written to `Mailing_Street`, `Mailing_City`,
	`Mailing_State`, `Mailing_Zip`, `Mailing_Country`, and `Contact_Status`;
	`id`, `Module`, `Full_Name`, `Created_Time`, and `Modified_Time` are ignored.
	`Company` is ignored for Contacts because Zoho links a Contact's company
	through the `Account_Name` lookup, which cannot be set from a name. Any other
	key is sent as a Zoho Contacts field API name (for example `Phone`,
	`Mobile`, `Lead_Source`, `Description`). At most `EXPORT_MAX_RECORDS`
	(default 200) records per request, written in batches of 100; a record with
	a missing or invalid email fails without stopping the others.

2. Read Leads and Contacts created in a date range from Zoho CRM:

	```http
	GET /zoho/crm/v8/Leads?created_from=2026-10-01&created_to=2026-10-05
	```

	| Parameter      | Required | Description |
	| -------------- | -------- | ----------- |
	| `created_from` | yes      | Inclusive start of `Created_Time`: `YYYY-MM-DD` (start of day) or ISO 8601 datetime |
	| `created_to`   | yes      | Inclusive end of `Created_Time`: `YYYY-MM-DD` (end of day) or ISO 8601 datetime |

	Response:

	```json
	{
	  "data": [
	    {"id": "...", "Module": "Contacts", "First_Name": "Ada", "Last_Name": "Lovelace", "Email": "ada@example.com", "...": "..."},
	    {"id": "...", "Module": "Leads", "First_Name": "Alan", "Last_Name": "Turing", "Email": "alan@example.com", "...": "..."}
	  ],
	  "info": {"count": 2, "more_records": false}
	}
	```

	Every Lead and Contact created in the range is returned in one response,
	sorted by `Created_Time`, newest first; the service pages through Zoho
	itself. `Module` is `"Leads"` or `"Contacts"`, and `id` is that module's
	record id. Every record has the same keys (`null` when empty):

	| Key | From Leads | From Contacts |
	| --- | ---------- | ------------- |
	| `First_Name`, `Last_Name`, `Full_Name`, `Email`, `Phone`, `Mobile`, `Lead_Source`, `Created_Time`, `Modified_Time` | same name | same name |
	| `Company`     | `Company`     | `Account_Name` (account name) |
	| `Street`      | `Street`      | `Mailing_Street` |
	| `City`        | `City`        | `Mailing_City` |
	| `State`       | `State`       | `Mailing_State` |
	| `Zip_Code`    | `Zip_Code`    | `Mailing_Zip` |
	| `Country`     | `Country`     | `Mailing_Country` |
	| `Lead_Status` | `Lead_Status` | `Contact_Status` |

	The service uses Zoho's search API at 200 records per page. Zoho caps a
	search at 2000 records, so larger ranges are split automatically and the
	results combined. Date-only values and datetimes without an offset use
	`CRM_TIMEZONE`. A range with no records returns an empty `data` list.
	Missing or invalid dates, or `created_from` after `created_to`, return
	HTTP 422.

3. Choose a Campaigns list and add emails to it:

	```http
	GET /zoho/lists
	```

	Returns every Campaigns list (all pages) as
	`[{"list_id":"...","list_name":"..."}]`. `list_id` is the Zoho list key to
	send back as `list_key`.

	```http
	POST /zoho/lists/members
	Content-Type: application/json

	{"list_key":"campaigns-list-key","emails":["ada@example.com","alan@example.com"]}
	```

	Response:

	```json
	{
	  "list_key": "campaigns-list-key",
	  "list_name": "October webinar",
	  "results": [
	    {"email": "ada@example.com", "status": "success"},
	    {"email": "alan@example.com", "status": "success"}
	  ],
	  "total": 2,
	  "succeeded": 2,
	  "failed": 0
	}
	```

	The list is resolved by `list_key`, then by case-insensitive `list_name`,
	then by the `ZOHO_LIST_KEY` default. If none matches and `list_name` is
	given, the list is created (Zoho requires one email to create a list, so
	the first address seeds it). The response's `list_key` is the key to use in
	step 4. A Campaigns list member is just an email address; it does not need
	to be a CRM Lead or Contact. Duplicates are removed, invalid addresses fail
	individually, and emails are added in Zoho's batches of 10. At most
	`EXPORT_MAX_RECORDS` emails per request.

4. Create a draft email campaign:

	```http
	POST /zoho/campaigns
	Content-Type: application/json

	{"campaign_name":"October webinar","subject":"Join our live webinar","from_email":"events@yourdomain.com","from_name":"AG Fintax","list_keys":["campaigns-list-key"],"content_url":"https://yourdomain.com/emails/october-webinar.html"}
	```

	Returns `{"campaign_key":"...","message":"..."}`. `from_email` must be a
	sender address verified in Zoho Campaigns. `content_url` must be a public
	`http(s)` URL serving the email's HTML; Zoho fetches it when the campaign is
	created. Without content a campaign cannot be sent. The campaign is created
	as a **draft**; nothing is sent until step 5.

5. Send the campaign now, or schedule it:

	```http
	POST /zoho/campaigns/{campaign_key}/send
	Content-Type: application/json

	{"schedule_at":"2026-10-10T09:30","timezone":"America/Chicago"}
	```

	With no body (or no `schedule_at`) the campaign is **sent immediately** to
	every list member. `schedule_at` is a local date and time without an
	offset, in 5-minute steps, and must be in the future; `timezone` is an IANA
	zone and defaults to `CRM_TIMEZONE`. Returns Zoho's status, for example
	`{"campaign_status":"...","message":"..."}`. Zoho may hold a campaign for
	review before it goes out.

	Check progress and results with `GET /zoho/campaigns/{campaign_key}`
	(`campaign_status`, `associated_mailing_lists`, and `reports` with sent,
	delivered, opens, clicks, bounces, and unsubscribes). `GET /zoho/campaigns`
	lists recent campaigns; it accepts `status` (`all`, `drafts`, `scheduled`,
	`inprogress`, `sent`, ...), `from_index` (default 1), and `range` (1–100,
	default 20).

`GET /health` returns `{"status":"ok"}` for load balancer health checks.

### Errors and CORS

| Status | Cause                                                        |
| ------ | ------------------------------------------------------------ |
| 422    | Invalid body or query: missing or invalid dates, more than `EXPORT_MAX_RECORDS` records or emails, no usable list, missing campaign fields, a non-http(s) `content_url`, or an invalid schedule |
| 502    | Zoho request failed (`{"detail":"Zoho request failed: ..."}`) |

Browser origins are controlled by the comma-separated `CORS_ORIGINS` setting;
only `GET`/`POST` with a `Content-Type` header are allowed.

Sending a campaign emails real people and cannot be undone. Restrict who can
reach `POST /zoho/campaigns/{campaign_key}/send`; this service has no
authentication of its own, so put it behind your application's auth or a
private network.

## Configuration

Copy `.env.example` to `.env` and provide Zoho OAuth credentials:

```dotenv
EXPORT_MAX_RECORDS=200
# IANA timezone for date-only Leads filters (default UTC).
CRM_TIMEZONE=Asia/Kolkata
# Optional default list for POST /zoho/lists/members when no list_key/list_name is sent.
ZOHO_LIST_KEY=your_campaigns_list_key
ZOHO_CLIENT_ID=...
ZOHO_CLIENT_SECRET=...
ZOHO_REFRESH_TOKEN=...
ZOHO_REGION=us
ZOHO_SOURCE=zohoexport
CORS_ORIGINS=http://localhost:3000,http://localhost:5173
```

`ZOHO_REGION` is one of `us`, `eu`, `in`, `au`, `jp`, `uk`, `ca`, `sa`, `cn`
and selects the accounts, Campaigns, and CRM hosts. Optional Zoho settings:

| Variable                  | Purpose                                                      |
| ------------------------- | ------------------------------------------------------------ |
| `ZOHO_ACCESS_TOKEN`       | Static token for short-lived local checks (never refreshed)  |
| `ZOHO_ACCOUNTS_URL`, `ZOHO_CAMPAIGNS_URL`, `ZOHO_CRM_API_URL` | Custom data-center endpoints |
| `ZOHO_TOKEN_CACHE_FILE`   | Persist the access token across restarts                     |
| `ZOHO_TIMEOUT_SECONDS`    | HTTP timeout (default 30)                                    |
| `ZOHO_MAX_RETRIES`        | Campaigns transport retries (default 2)                      |

Use a refresh token for unattended service operation. Do not commit `.env`.

To provision a refresh token, create a Self Client in the
[Zoho API Console](https://api-console.zoho.com), generate a grant code with
`ZohoCampaigns.contact.ALL,ZohoCampaigns.campaign.ALL,ZohoCRM.modules.leads.READ,ZohoCRM.modules.contacts.ALL`
(`READ` on Leads and Contacts for step 2; `CREATE` and `WRITE` on Contacts for
step 1; `ZohoCampaigns.contact.ALL` for lists and
`ZohoCampaigns.campaign.ALL` to create, send, and report on campaigns),
then exchange that short-lived code at the OAuth token endpoint for the
long-lived refresh token.
Store the resulting value as `ZOHO_REFRESH_TOKEN`; the service keeps one Zoho
client per process and refreshes its access token automatically, staying well
inside Zoho's limit of 10 token refreshes per 10 minutes. Zoho settings are
validated at startup, so missing credentials stop the server from starting.
Keep client credentials and tokens out of source control.

## Run and Test

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run zohoexport-api
uv run pytest
```

The root command `uv run zohoexport` starts the same API server. The tests
need no `.env` or external services.

Build and run the container image (Python 3.14, runs as a non-root user,
listens on port 8000, has a `/health` HEALTHCHECK, no `.env` baked in; pass
settings as environment variables):

```sh
docker build --platform linux/amd64 -t zoho-export-backend .
docker run --rm -p 8000:8000 --env-file .env zoho-export-backend
```

## Project Layout

```
src/zohoexport/
  api.py      FastAPI routes and server entry point
  app.py      ZohoExportApp: Contacts/Leads, Campaigns lists, and campaign workflow
  config.py   Service settings (EXPORT_MAX_RECORDS, CRM_TIMEZONE, ZOHO_LIST_KEY, CORS_ORIGINS)
  _zoho/      Private bundled Zoho CRM and Campaigns client
tests/        Workflow, HTTP, and CRM client tests (no network)
```

The integration implementation and its tests originated in the sibling
`zohointegration` project; they are now bundled privately here, so this service
installs and runs without that sibling checkout.
