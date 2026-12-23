from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ibex_api import main


def test_all_modules_install_when_setting_is_empty():
    assert [m.key for m in main.installed_modules("")] == list(main.MODULE_KEYS)


def test_setting_picks_modules_and_ignores_spaces():
    assert [m.key for m in main.installed_modules(" lead_hub , crm_zoho ")] == ["lead_hub", "crm_zoho"]


def test_unknown_module_is_refused():
    with pytest.raises(ValueError, match="unknown modules"):
        main.installed_modules("lead_hub,crm_hubspot")


def _fake_module(key, prefix, fail=False):
    @asynccontextmanager
    async def lifespan(_):
        if fail:
            raise RuntimeError("missing secret")
        yield

    sub = FastAPI(lifespan=lifespan)

    @sub.get("/ping")
    def ping():
        return {"module": key}

    return main.Module(key, prefix, f"fake:{key}"), sub


def test_modules_mount_under_prefixes_and_a_failed_start_stays_contained(monkeypatch):
    good, good_app = _fake_module("lead_hub", "/hub")
    bad, bad_app = _fake_module("crm_zoho", "/zoho", fail=True)
    apps = {"lead_hub": good_app, "crm_zoho": bad_app}
    monkeypatch.setattr(main, "MODULES", (good, bad))
    monkeypatch.setattr(main, "MODULE_KEYS", ("lead_hub", "crm_zoho"))
    monkeypatch.setattr(main, "_load", lambda m: apps[m.key])

    with TestClient(main.create_app("")) as client:
        assert client.get("/hub/ping").json() == {"module": "lead_hub"}
        assert client.get("/health").json() == {
            "status": "ok",
            "modules": {"lead_hub": "ok", "crm_zoho": "failed to start"},
        }


def test_module_left_out_is_not_mounted(monkeypatch):
    good, good_app = _fake_module("lead_hub", "/hub")
    other, other_app = _fake_module("crm_zoho", "/zoho")
    apps = {"lead_hub": good_app, "crm_zoho": other_app}
    monkeypatch.setattr(main, "MODULES", (good, other))
    monkeypatch.setattr(main, "MODULE_KEYS", ("lead_hub", "crm_zoho"))
    monkeypatch.setattr(main, "_load", lambda m: apps[m.key])

    with TestClient(main.create_app("lead_hub")) as client:
        assert client.get("/zoho/ping").status_code == 404
        assert client.get("/health").json()["modules"] == {"lead_hub": "ok"}
