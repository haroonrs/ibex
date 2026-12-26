# ibex-api

Every Growth Suite backend in one FastAPI app. Each module is mounted under the prefix the frontend uses for it:

| Module | Prefix | Docs |
|---|---|---|
| Lead Hub | `/hub` | `ibex_api/modules/lead_hub/README.md` |
| Lead Finder | `/lead` | `ibex_api/modules/lead_finder/README.md` |
| Zoho | `/zoho` | `ibex_api/modules/crm_zoho/README.md` |
| Bitrix | `/bitrix` | `ibex_api/modules/crm_bitrix/README.md` |
| Ad Studio | `/ad` | `ibex_api/modules/ad_studio/README.md` |
| Apollo.io | `/apollo` | `web/README.md`, "Apollo.io: backend contract" |

A module's routes are unchanged under its prefix: the Lead Hub's `GET /leads` is now `GET /hub/leads`. The module READMEs predate the merge, so their run commands and ports no longer apply.

## Run

```powershell
Copy-Item .env.example .env   # then fill in the secrets
uv sync
uv run uvicorn ibex_api.main:app --reload --port 8000
```

Or with Docker, including Lead Finder's SearXNG sidecar: `docker compose up --build`.

- `IBEX_MODULES=lead_hub,crm_zoho` loads only those modules. Unset loads all of them.
- `GET /health` reports each module: `ok`, or `failed to start` (for example Zoho without credentials). The other modules keep running.
- Run one worker. Lead Finder keeps its jobs in memory and Bitrix rotates its refresh token.

## Test

```powershell
uv run python -m pytest
```

Tests are in `tests/<module>/`. `tests/test_main.py` covers module selection, mounting and startup.

## Layout

```
ibex_api/
  main.py          mounts the modules, /health
  modules/         one folder per former service
migrations/
  lead_hub/        schema and numbered SQL migrations, run by hand
deploy/searxng/    SearXNG settings for the sidecar
tests/
```
