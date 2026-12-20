from __future__ import annotations

from datetime import date

import httpx
from psycopg_pool import AsyncConnectionPool

from app.adapters.postgres_repo import PostgresPaymentRepository
from app.config import Settings
from app.main import create_app
from app.rag.retriever import PgVectorPolicyRetriever
from app.rag.schemas import DeterministicHashEmbeddingProvider


async def test_admin_api_auth_and_seed_vendor_and_policy(pg_pool: AsyncConnectionPool) -> None:
    app = create_app(
        Settings(app_env="test", admin_api_key="super-secret-admin"),
        db_pool=pg_pool,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Missing / bad key -> 401
        unauth = await client.post("/v1/admin/policies", json=[])
        assert unauth.status_code == 401
        assert "X-Correlation-ID" in unauth.headers

        # Upsert vendor
        v_resp = await client.post(
            "/v1/admin/vendors",
            headers={"X-Admin-Api-Key": "super-secret-admin", "X-Correlation-ID": "cid-adm-1"},
            json={
                "vendor_id": "v-admin-1",
                "name": "Admin Vendor",
                "tax_id": "12.345.678/0001-90",
                "status": "ACTIVE",
                "denylisted": False,
                "registered_destination": {"method": "PIX", "pix_key": "ok@admin.com"},
                "bank_updated_at": "2026-01-10T00:00:00Z",
            },
        )
        assert v_resp.status_code == 200
        assert v_resp.headers["X-Correlation-ID"] == "cid-adm-1"

        # Ingest active policy
        policy_text = "Admin ingested SaaS auto approval policy for engineering."
        p_resp = await client.post(
            "/v1/admin/policies",
            headers={"X-Admin-Api-Key": "super-secret-admin"},
            json=[
                {
                    "policy_code": "POL-ADM-001",
                    "clause_id": "POL-ADM-001#1",
                    "version": "2026.1",
                    "status": "ACTIVE",
                    "effective_from": "2026-01-01",
                    "effective_to": "2026-12-31",
                    "content": policy_text,
                    "metadata": {"categories": ["SAAS"]},
                }
            ],
        )
        assert p_resp.status_code == 200
        assert p_resp.json()["count"] == 1

    repo = PostgresPaymentRepository(pg_pool)
    vendor = await repo.get_vendor("v-admin-1")
    assert vendor is not None
    assert vendor.name == "Admin Vendor"

    retriever = PgVectorPolicyRetriever(pg_pool, DeterministicHashEmbeddingProvider())
    found = await retriever.retrieve_active(
        query_text=policy_text,
        ref_date=date(2026, 12, 20),
        category="SAAS",
    )
    assert [c.clause_id for c in found] == ["POL-ADM-001#1"]
