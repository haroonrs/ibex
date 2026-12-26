# Lead Hub API

REST API for reading campaign contacts and ingesting web-scraped, Bitrix24, Zoom
webinar, and file-uploaded leads into the tables defined by `rds_lead_schema.sql`.

## Configuration

Create a local `.env` file (do not commit it) with either a connection URL:

```dotenv
DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DATABASE
DB_SSLMODE=require
```

Or provide the connection fields separately:

```dotenv
DB_HOST=your-rds-endpoint.amazonaws.com
DB_PORT=5432
DB_NAME=your_database
DB_USER=your_user
DB_PASSWORD=your_password
DB_SSLMODE=require
```

The connection fields accept either the `DB_*` names above or the equivalent
`RDS_*` names (`RDS_HOST`, `RDS_PORT`, `RDS_DATABASE`, `RDS_USER`,
`RDS_PASSWORD`, `RDS_SSLMODE`, and `RDS_SCHEMA`).

The database must already contain the objects created by `rds_lead_schema.sql`
(the seeded `lead_source` table, the lead tables, and the `v_campaign_contact`
view). The app looks for them in the `leadsource` schema; set `DB_SCHEMA` if they
are somewhere else (for example `DB_SCHEMA=public`). Each connection's search
path is set to that schema followed by `public`.
### Choosing AWS RDS or Supabase

`LEAD_HUB_DATABASE` picks the one Postgres the Lead Hub uses for every read and write:
`aws` (the default, configured as above) or `supabase`. Only the chosen database is
used. Switching does not copy leads: the other database keeps what was written to it,
and the Lead Hub page shows only the chosen one. `GET /database` reports the choice and
whether it answers, as `{"database", "schema", "reachable", "error"}`, without
credentials; the Lead Hub page shows it above the date range.

To use Supabase:

1. In the Supabase project, open **Connect** and copy the **Session pooler**
   connection string (IPv4; the direct host is IPv6-only). Fill in the password.
2. Create the tables once. In the SQL editor, run this line followed by the whole of
   [`rds_lead_schema.sql`](../../../migrations/lead_hub/rds_lead_schema.sql), in one run:

   ```sql
   CREATE SCHEMA IF NOT EXISTS leadsource; SET search_path TO leadsource, public, extensions;
   ```

   Or with psql (Docker's `postgres:17-alpine` image has it), from `api/`:

   ```bash
   { echo "CREATE SCHEMA IF NOT EXISTS leadsource; SET search_path TO leadsource, public, extensions;"; \
     cat migrations/lead_hub/rds_lead_schema.sql; } | psql "$SUPABASE_DB_URL" -v ON_ERROR_STOP=1
   ```

   The full schema already includes every numbered migration. Later migrations are run
   the same way.
3. Leave `leadsource` out of Supabase's exposed schemas (API settings), so the leads are
   reachable only through this API, not Supabase's public Data API.
4. Set `LEAD_HUB_DATABASE=supabase` and `SUPABASE_DB_URL`, and restart the API.

For Supabase the connection turns off prepared statements (Supabase's poolers don't
keep them), and sets the search path to `leadsource, public, extensions` with
`SET LOCAL` inside each request's transaction, since the pooler doesn't reliably pass
startup options on. `DB_SCHEMA` applies to both databases. To move existing leads
from RDS, `pg_dump --schema=leadsource --data-only` from RDS and restore into
Supabase before switching.

Keep credentials in deployment secrets (for example, AWS Secrets Manager injected
as environment variables) in AWS; do not bake `.env` into the container image.

## Run locally

```powershell
uv pip install -e .
uv run uvicorn leadhubexport.app:app --reload
```

Open `http://localhost:8000/docs` for the interactive API documentation.

## Tests

The tests replace the database connection with a fake, so no database is needed:

```powershell
uv run pytest
```

## API Endpoints

Complete example requests and responses for every endpoint, including bulk
requests and error responses, are in [`samples/`](samples/). The tests in
`tests/test_samples.py` check that they match what the API accepts and returns.

`GET /leads?from=2026-01-01&to=2026-01-31` returns complete rows from
`v_campaign_contact`. Both dates are required and inclusive; timestamps are
interpreted in UTC. The response fields are `source_code`, `lead_id`, `email`,
`first_name`, `last_name`, `phone`, `company`, `job_title`, `city`, `country`,
`zoho_sync_status`, `zoho_contact_id`, and `ingested_at`.

`POST /webScrapingLeads` accepts a lead object. Use `lead_type` (`individual` or
`company`); for company leads, include company columns either at the top level or
under `company`/`company_details`. The source is resolved from the seeded
`WEB_SCRAPING` row. The original body is retained in `raw_payload`.

```json
{
  "lead_type": "company",
  "lead_source": "example-directory",
  "company_name": "Acme Inc.",
  "email": "person@acme.example",
  "first_name": "Alex",
  "company": {"legal_name": "Acme Inc.", "domain": "acme.example", "industry": "Technology"}
}
```

`POST /bitrixLeads` accepts a Bitrix lead object. `id` and `createdTime` are
required; camelCase Bitrix fields and corresponding database-style names are
accepted. The source is `BITRIX24`.

```json
{"id": "123", "createdTime": "2026-10-01T10:00:00Z", "assignedById": 5, "stageId": "IN_PROCESS", "isManualOpportunity": "N"}
```

`POST /zoomWebinarLeads` accepts webinar metadata and a `registrants` array. The
webinar object may be nested under `webinar` or supplied at the top level. Each
registrant requires `id` (or `registrant_id`) and `email`. Both webinar and
registrant writes are one transaction; the source is `ZOOM_WEBINAR`.

```json
{
  "webinar": {"id": 987654, "topic": "Product webinar", "start_time": "2026-10-01T17:00:00Z"},
  "registrants": [{"id": "reg-1", "email": "person@example.com", "first_name": "Alex", "custom_questions": []}]
}
```

### File upload leads

`POST /fileUploadLeads` takes the rows of a lead file uploaded in the frontend. The
frontend parses the file (template:
[`samples/lead-upload-template.csv`](samples/lead-upload-template.csv)) and sends the
rows as JSON:

```json
{
  "file_name": "lead-upload-template.csv",
  "uploaded_by": "ops@example.com",
  "records": [{"first_name": "Harry", "last_name": "Potter", "email": "hp@example.com", "zip_code": "96524"}]
}
```

Leads are written to `file_upload_lead` with the source `FILE_UPLOAD`. Each request
also gets one `file_upload_batch` row (file name, uploader, row count), and every lead
records the `upload_id` of the latest upload it appeared in. The response is
`{"upload_id": 401, "row_count": 1, "lead_ids": [4001]}`, with one lead ID per record
in request order.

The record fields are the template columns: `first_name`, `last_name`, `email`,
`phone`, `address_line1`, `address_line2`, `city`, `state`, `country`, `zip_code`,
`company_name`, and `job_title` (camelCase names such as `firstName` are also
accepted). Only `email` is required, because Zoho Campaigns contacts are keyed by
email. Leads are upserted by email, so uploading a lead again updates the existing row.
Values are trimmed and blank values are stored as NULL; the original record is kept in
`raw_payload`, including any extra fields. A request can hold at most 1000 records. If
any record is invalid, nothing is written and the error names the record, for example
`records[2]: Missing required field: email`.

Existing databases need [`migrations/001_file_upload_leads.sql`](migrations/001_file_upload_leads.sql)
run once. It adds the `FILE_UPLOAD` source and the two tables, and it includes them
in `v_campaign_contact`, so `GET /leads` returns uploaded leads too.

### Apollo.io leads

`POST /apolloLeads` takes one lead object or an array of them (at most 1000), sent by
the Apollo module after a person approves them. `origin` is `search` (found in
Apollo's database, email revealed with credits) or `saved_contact` (a contact saved in
the Apollo account); it defaults to `search`. `email` is required and leads are upserted
by email, so sending a lead again updates it; a later record without
`apollo_person_id`, `apollo_contact_id` or `phone` keeps the stored value. The other
fields are `first_name`, `last_name`, `email_status`, `job_title`, `seniority`,
`linkedin_url`, `company_name`, `company_domain`, `industry`, `city`, `state` and
`country`; the whole record (including Apollo's own object under `apollo`) is kept in
`raw_payload`. Leads are written to `apollo_lead` with the source `APOLLO`. The response
is `{"lead_id", "email"}` per record, an array for an array.

Existing databases need [`002_apollo_leads.sql`](../../../migrations/lead_hub/002_apollo_leads.sql)
run once, after 001. It adds the `APOLLO` source and the table, and includes it in
`v_campaign_contact`, so `GET /leads` returns Apollo leads too.

All POST endpoints return HTTP 201 with the inserted lead ID(s). Company rows
are inserted for company web-scraping leads and shared when domain or Google
Place ID already exists. `/health` is a process health check, not a DB check.

### Bulk requests

Every POST endpoint also accepts a JSON array of the objects shown above (for
`/zoomWebinarLeads`, an array of webinar objects, each with its own
`registrants`). The response is then an array of results in the same order as
the request.

```json
[
  {"id": "123", "createdTime": "2026-10-01T10:00:00Z", "stageId": "IN_PROCESS"},
  {"id": "124", "createdTime": "2026-10-01T11:00:00Z", "stageId": "NEW"}
]
```

- Every record is validated before anything is written. If any record is
  invalid, the request fails with HTTP 422 and the error names the record's
  position, for example `[1]: Missing required field: createdTime`.
- All records in a request are written in one transaction, so they are either
  all saved or none are.
- A request may contain up to 1,000 records (`MAX_BATCH_SIZE`); larger requests
  get HTTP 413. An empty array gets HTTP 422.

## Container

Build and run locally:

```powershell
docker build -t leadhubexport .
docker run --env-file .env -p 8000:8000 leadhubexport
```

The container listens on port 8000. Configure the same environment variables in
the AWS deployment rather than copying `.env` into the image.
