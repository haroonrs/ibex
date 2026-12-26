# ibex: AGFinTax Growth Suite monorepo

Two projects, each building one container image:

| Folder | Image | Role |
|---|---|---|
| `web` | ibex-web | Next.js UI and server-side proxies |
| `api` | ibex-api | Every backend module in one FastAPI app |

ibex-api serves each module under its own prefix:

| Module | Prefix | Was |
|---|---|---|
| `lead_hub` | `/hub` | leadhub-export |
| `lead_finder` | `/lead` | leadscraping-backend |
| `crm_zoho` | `/zoho` | zoho-export-backend |
| `crm_bitrix` | `/bitrix` | bitrix-export-backend |
| `ad_studio` | `/ad` | ad-generator-baseline |
| `apollo` | `/apollo` | (new) |

Run each project's commands from inside its folder. See `CLAUDE.md`, and the target design in the "Ibex Growth Suite: Azure target architecture" doc.
