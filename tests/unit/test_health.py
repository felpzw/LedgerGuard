from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


class _StaticReadinessChecker:
    def __init__(self, ready: bool, detail: str) -> None:
        self._ready = ready
        self._detail = detail

    async def check_ready(self) -> tuple[bool, str]:
        return self._ready, self._detail


def test_healthz_returns_ok() -> None:
    app = create_app(Settings(app_env="test"))
    client = TestClient(app)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "detail": "alive"}


def test_readyz_reports_ready_and_not_ready() -> None:
    ready_app = create_app(
        Settings(app_env="test"),
        readiness_checker=_StaticReadinessChecker(True, "postgres+pgvector ready"),
    )
    assert TestClient(ready_app).get("/readyz").status_code == 200

    unready_app = create_app(
        Settings(app_env="test"),
        readiness_checker=_StaticReadinessChecker(False, "pgvector missing"),
    )
    resp = TestClient(unready_app).get("/readyz")
    assert resp.status_code == 503
    assert resp.json()["status"] == "not_ready"


def test_migration_sql_contains_required_invariants() -> None:
    sql_path = Path(__file__).resolve().parents[2] / "migrations" / "001_init.sql"
    sql = sql_path.read_text(encoding="utf-8")
    assert "CREATE EXTENSION IF NOT EXISTS vector" in sql
    assert "CREATE EXTENSION IF NOT EXISTS pgcrypto" in sql
    assert "USING hnsw (embedding vector_cosine_ops)" in sql
    assert "prevent_audit_mutation()" in sql
    assert "BEFORE UPDATE OR DELETE ON audit_events" in sql


def test_create_app_auto_bootstraps_pool_outside_test_env() -> None:
    app = create_app(Settings(app_env="development"))
    assert app.state.manage_pool is True
    assert app.state.db_pool is not None
    assert app.state.readiness_checker is not None
    assert app.state.payment_repo is not None
    assert app.state.task_queue is not None
