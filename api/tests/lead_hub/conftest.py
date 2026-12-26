from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

import ibex_api.modules.lead_hub.app as app_module


class FakeCursor:
    def __init__(self, db: FakeDatabase) -> None:
        self.db = db

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *exc: Any) -> None:
        pass

    def execute(self, sql: str, params: Any = None) -> None:
        self.db.executed.append((" ".join(sql.split()), params))

    def executemany(self, sql: str, params_seq: Any, returning: bool = False) -> None:
        self.batch_size = 0
        for params in params_seq:
            self.execute(sql, params)
            self.batch_size += 1

    def results(self) -> Any:
        for _ in range(self.batch_size):
            yield self

    def fetchone(self) -> Any:
        return self.db.fetchone_results.pop(0)

    def fetchall(self) -> list[Any]:
        return self.db.fetchall_result


class FakeDatabase:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.fetchone_results: list[Any] = []
        self.fetchall_result: list[Any] = []

    def __enter__(self) -> FakeDatabase:
        return self

    def __exit__(self, *exc: Any) -> None:
        pass

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def execute(self, sql: Any, params: Any = None) -> None:
        # Connection.execute, used to set Supabase's search path.
        text = sql.as_string(None) if hasattr(sql, "as_string") else str(sql)
        self.executed.append((" ".join(text.split()), params))

    def statements(self, prefix: str) -> list[tuple[str, Any]]:
        return [(sql, params) for sql, params in self.executed if sql.startswith(prefix)]


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> FakeDatabase:
    database = FakeDatabase()
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/db")
    monkeypatch.setattr(app_module.psycopg, "connect", lambda *args, **kwargs: database)
    return database


@pytest.fixture
def client() -> TestClient:
    return TestClient(app_module.app)


