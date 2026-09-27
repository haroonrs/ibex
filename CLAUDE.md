# Zoho Export Service

## Purpose

This project is the single backend for fetching lead records from RDS and
exporting all or selected records to Zoho Campaigns. Calling applications use
the HTTP API or the `ZohoExportApp` class. The bundled Zoho client under
`src/zohoexport/_zoho/` is an internal implementation detail; do not add
frontend-facing routes that proxy individual Zoho API methods.

## Commands

```sh
uv sync
uv run pytest
uv run zohoexport-api
```

## Architecture

- `app.py` defines `ZohoExportApp`, the application-level wrapper, and the
  date-filtered RDS query implementation.
- `api.py` exposes only `GET /records`, `GET /zoho/lists`, and
  `POST /zoho/export` and converts request/response data to JSON.
- `config.py` loads the merged RDS and Zoho configuration from environment
  variables or `.env`.
- `_zoho/` contains private bundled Campaigns and CRM clients. Keep them
  private to the export service and route application workflows through
  `ZohoExportApp`.
- `tests/` covers date ranges, list resolution, ordered Leads/Contacts/list
  writes, partial outcomes, and batching without external services.

The fetch endpoint accepts inclusive ISO dates. The export endpoint accepts a
JSON object with a `records` array, so the caller controls whether it submits
the full result set or only selected records. CRM v8 create requests are
limited to 100 records and Campaigns list additions to 10 email addresses per
call. Zoho errors are reported per record or batch; failed Leads are not
created as Contacts, and failed Contacts are not added to the Campaigns list.

RDS environment variables use the `RDS_` prefix and Zoho client settings use
`ZOHO_`. `CORS_ORIGINS` is a comma-separated list of allowed frontend origins.
Never commit `.env` or credentials.