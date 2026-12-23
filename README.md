# ibex: AGFinTax Growth Suite monorepo

One repository holding the Growth Suite's six projects, each in its own folder with its full git history:

| Folder | Role |
|---|---|
| `frontend` | Next.js UI and server-side proxies |
| `ad-generator-baseline` | Ad copy, flyers, social posting, paid campaigns |
| `leadscraping-backend` | Lead Finder: discovery and enrichment |
| `zoho-export-backend` | Zoho CRM Contacts, Campaigns lists and emails |
| `bitrix-export-backend` | Reads Bitrix24 leads |
| `leadhub-export` | Lead Hub (Postgres) |

Each project keeps its own dependencies, `.env` and Dockerfile; run its commands from inside its folder. See `CLAUDE.md`.
