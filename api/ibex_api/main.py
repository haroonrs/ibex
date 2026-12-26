"""ibex-api: every Growth Suite backend served from one process.

Each module is still its own FastAPI app, mounted under the prefix the frontend
already uses for it (/ad, /lead, /zoho, /bitrix, /hub). Its routes, responses
and errors are unchanged; only the base URL moves. Run it with a single worker:
Lead Finder keeps its jobs in memory and Bitrix rotates its refresh token.

    uv run uvicorn ibex_api.main:app --port 8000
"""

from __future__ import annotations

import importlib
import logging
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI

logger = logging.getLogger("ibex_api")


@dataclass(frozen=True)
class Module:
    key: str
    prefix: str
    app_path: str  # "package.module:attribute"


# Order matters only for startup logs. Prefixes match the frontend's /api/<prefix> proxies.
MODULES = (
    Module("lead_hub", "/hub", "ibex_api.modules.lead_hub.app:app"),
    Module("lead_finder", "/lead", "ibex_api.modules.lead_finder.backend.main:app"),
    Module("crm_zoho", "/zoho", "ibex_api.modules.crm_zoho.api:app"),
    Module("crm_bitrix", "/bitrix", "ibex_api.modules.crm_bitrix.api:app"),
    Module("ad_studio", "/ad", "ibex_api.modules.ad_studio.backend.main:app"),
    Module("apollo", "/apollo", "ibex_api.modules.apollo.api:app"),
)
MODULE_KEYS = tuple(m.key for m in MODULES)


def installed_modules(setting: str | None = None) -> list[Module]:
    """Modules named in IBEX_MODULES (comma-separated); all of them when unset."""
    raw = os.getenv("IBEX_MODULES", "") if setting is None else setting
    wanted = [k.strip() for k in raw.split(",") if k.strip()]
    if not wanted:
        return list(MODULES)
    unknown = sorted(set(wanted) - set(MODULE_KEYS))
    if unknown:
        raise ValueError(f"IBEX_MODULES names unknown modules {unknown}; choose from {list(MODULE_KEYS)}")
    return [m for m in MODULES if m.key in wanted]


def _load(module: Module) -> FastAPI:
    # Imported only when installed, so a module left out needs neither its
    # packages' side effects nor its secrets.
    path, attr = module.app_path.split(":")
    return getattr(importlib.import_module(path), attr)


def create_app(setting: str | None = None) -> FastAPI:
    modules = installed_modules(setting)
    sub_apps = {m.key: _load(m) for m in modules}
    status: dict[str, str] = {m.key: "starting" for m in modules}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Starlette does not run a mounted app's startup or shutdown, so run
        # each module's here. A module that fails to start is reported on
        # /health and keeps failing its own requests, but the others still run.
        async with AsyncExitStack() as stack:
            for key, sub in sub_apps.items():
                try:
                    await stack.enter_async_context(sub.router.lifespan_context(sub))
                    status[key] = "ok"
                except Exception:
                    logger.exception("Module %s failed to start", key)
                    status[key] = "failed to start"
            yield

    app = FastAPI(title="Ibex API", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, object]:
        return {"status": "ok", "modules": dict(status)}

    for m in modules:
        app.mount(m.prefix, sub_apps[m.key], name=m.key)
    return app


app = create_app()
