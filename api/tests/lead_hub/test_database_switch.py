"""LEAD_HUB_DATABASE picks AWS RDS or Supabase for every read and write."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

import ibex_api.modules.lead_hub.app as app_module
from tests.lead_hub.conftest import FakeDatabase

SUPABASE_URL = "postgresql://postgres.abcd:secret@aws-0-us-east-2.pooler.supabase.com:5432/postgres"
LEAD = {"origin": "search", "email": "a@example.com"}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LEAD_HUB_DATABASE", "DATABASE_URL", "SUPABASE_DB_URL", "DB_HOST", "DB_NAME",
                 "DB_USER", "DB_PASSWORD", "DB_SCHEMA", "RDS_HOST"):
        monkeypatch.delenv(name, raising=False)
    # Ignore any local .env file.
    monkeypatch.setitem(app_module.Settings.model_config, "env_file", None)


databases: list[FakeDatabase] = []


@pytest.fixture
def connects(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    databases.clear()

    def fake_connect(conninfo: str, **kwargs: Any) -> FakeDatabase:
        calls.append((conninfo, kwargs))
        db = FakeDatabase()
        db.fetchone_results = [(6,), (6001,)]
        databases.append(db)
        return db

    monkeypatch.setattr(app_module.psycopg, "connect", fake_connect)
    return calls


def _params(conninfo: str) -> dict[str, str]:
    return psycopg.conninfo.conninfo_to_dict(conninfo)


def test_aws_is_the_default_and_unchanged(monkeypatch, connects):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@rds.example.com:5432/leads")
    monkeypatch.setenv("SUPABASE_DB_URL", SUPABASE_URL)

    assert TestClient(app_module.app).post("/apolloLeads", json=LEAD).status_code == 201

    conninfo, kwargs = connects[0]
    params = _params(conninfo)
    assert params["host"] == "rds.example.com"
    assert params["sslmode"] == "require"
    assert params["options"] == "-c search_path=leadsource,public"
    assert "prepare_threshold" not in kwargs


def test_supabase_is_used_for_writes_when_selected(monkeypatch, connects):
    monkeypatch.setenv("LEAD_HUB_DATABASE", "supabase")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@rds.example.com:5432/leads")
    monkeypatch.setenv("SUPABASE_DB_URL", SUPABASE_URL)

    assert TestClient(app_module.app).post("/apolloLeads", json=LEAD).status_code == 201

    conninfo, kwargs = connects[0]
    params = _params(conninfo)
    assert params["host"] == "aws-0-us-east-2.pooler.supabase.com"
    assert params["user"] == "postgres.abcd"
    assert params["sslmode"] == "require"
    assert "options" not in params
    assert kwargs["prepare_threshold"] is None
    assert databases[0].executed[0] == ('SET LOCAL search_path TO "leadsource", public, extensions', None)


def test_supabase_reads_use_supabase_too(monkeypatch, connects):
    monkeypatch.setenv("LEAD_HUB_DATABASE", "supabase")
    monkeypatch.setenv("SUPABASE_DB_URL", SUPABASE_URL)

    response = TestClient(app_module.app).get("/leads", params={"from": "2026-12-01", "to": "2026-12-02"})

    assert response.status_code == 200
    assert _params(connects[0][0])["host"].endswith("supabase.com")


def test_selected_database_without_settings_answers_503(monkeypatch, connects):
    monkeypatch.setenv("LEAD_HUB_DATABASE", "supabase")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@rds.example.com:5432/leads")

    response = TestClient(app_module.app).post("/apolloLeads", json=LEAD)

    assert response.status_code == 503
    assert response.json() == {"detail": "Missing database configuration: SUPABASE_DB_URL"}
    assert connects == []


def test_unknown_database_is_refused(monkeypatch):
    monkeypatch.setenv("LEAD_HUB_DATABASE", "oracle")
    with pytest.raises(ValueError):
        app_module.Settings()


def test_database_endpoint_reports_the_choice_without_secrets(monkeypatch, connects):
    monkeypatch.setenv("LEAD_HUB_DATABASE", "supabase")
    monkeypatch.setenv("SUPABASE_DB_URL", SUPABASE_URL)

    body = TestClient(app_module.app).get("/database").json()

    assert body == {"database": "supabase", "schema": "leadsource", "reachable": True, "error": None}


def test_database_endpoint_hides_connection_errors(monkeypatch):
    monkeypatch.setenv("LEAD_HUB_DATABASE", "supabase")
    monkeypatch.setenv("SUPABASE_DB_URL", SUPABASE_URL)

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise psycopg.OperationalError('connection to server at "aws-0-us-east-2.pooler.supabase.com" failed')

    monkeypatch.setattr(app_module.psycopg, "connect", refuse)
    body = TestClient(app_module.app).get("/database").json()

    assert body["reachable"] is False
    assert "supabase.com" not in body["error"]
    assert body["error"].startswith("OperationalError")
