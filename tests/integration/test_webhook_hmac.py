from __future__ import annotations

import json
import time
from uuid import UUID

import httpx
from psycopg_pool import AsyncConnectionPool

from app.adapters.postgres_repo import PostgresPaymentRepository
from app.api.security import compute_hmac_signature
from app.config import Settings
from app.main import create_app

_SECRET = "test-webhook-secret"


def _payload_bytes(amount: str = "1500.00") -> bytes:
    return json.dumps(
        {
            "external_event_id": "evt-webhook-001",
            "vendor_id": "vendor-01",
            "vendor_name": "Acme Cloud",
            "vendor_tax_id": "12.345.678/0001-90",
            "invoice_number": "INV-1001",
            "cost_center": "CC-ENG",
            "category": "CLOUD",
            "amount": amount,
            "currency": "BRL",
            "issue_date": "2026-12-01",
            "due_date": "2026-12-30",
            "destination": {"method": "PIX", "pix_key": "billing@acme.com"},
        }
    ).encode("utf-8")


async def test_valid_hmac_returns_202_and_handles_idempotency(
    pg_pool: AsyncConnectionPool,
) -> None:
    app = create_app(
        Settings(app_env="test", webhook_hmac_secret=_SECRET),
        db_pool=pg_pool,
    )
    body = _payload_bytes()
    ts = str(int(time.time()))
    sig = compute_hmac_signature(secret=_SECRET, timestamp=ts, raw_body=body)
    headers = {
        "Content-Type": "application/json",
        "X-LedgerGuard-Signature": sig,
        "X-LedgerGuard-Timestamp": ts,
        "Idempotency-Key": "key-hmac-1",
    }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        start = time.monotonic()
        resp1 = await client.post("/v1/webhooks/charges", content=body, headers=headers)
        elapsed_ms = (time.monotonic() - start) * 1000
        assert resp1.status_code == 202
        assert elapsed_ms < 200
        data1 = resp1.json()
        assert data1["duplicate"] is False

        # Same Idempotency-Key + same payload -> 202 without duplicating job
        resp2 = await client.post("/v1/webhooks/charges", content=body, headers=headers)
        assert resp2.status_code == 202
        data2 = resp2.json()
        assert data2["duplicate"] is True
        assert data2["payment_run_id"] == data1["payment_run_id"]

        async with pg_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute("SELECT COUNT(*) AS cnt FROM async_jobs")
            row = await cur.fetchone()
            assert row is not None
            assert row["cnt"] == 1

        # Same Idempotency-Key + different payload -> 409 + audit event
        other_body = _payload_bytes(amount="2999.00")
        other_sig = compute_hmac_signature(secret=_SECRET, timestamp=ts, raw_body=other_body)
        resp3 = await client.post(
            "/v1/webhooks/charges",
            content=other_body,
            headers={**headers, "X-LedgerGuard-Signature": other_sig},
        )
        assert resp3.status_code == 409

    repo = PostgresPaymentRepository(pg_pool)
    events = await repo.list_audit_events(UUID(data1["payment_run_id"]))
    assert any(e["event_type"] == "IDEMPOTENCY_PAYLOAD_CONFLICT" for e in events)


async def test_invalid_signature_and_expired_timestamp_return_401(
    pg_pool: AsyncConnectionPool,
) -> None:
    app = create_app(
        Settings(app_env="test", webhook_hmac_secret=_SECRET),
        db_pool=pg_pool,
    )
    body = _payload_bytes()
    now = int(time.time())
    old_ts = str(now - 301)
    old_sig = compute_hmac_signature(secret=_SECRET, timestamp=old_ts, raw_body=body)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        bad_sig_resp = await client.post(
            "/v1/webhooks/charges",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-LedgerGuard-Signature": "sha256=" + "0" * 64,
                "X-LedgerGuard-Timestamp": str(now),
                "Idempotency-Key": "bad-sig-1",
            },
        )
        assert bad_sig_resp.status_code == 401

        expired_resp = await client.post(
            "/v1/webhooks/charges",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-LedgerGuard-Signature": old_sig,
                "X-LedgerGuard-Timestamp": old_ts,
                "Idempotency-Key": "expired-ts-1",
            },
        )
        assert expired_resp.status_code == 401


async def test_non_positive_decimal_amount_returns_json_422(
    pg_pool: AsyncConnectionPool,
) -> None:
    app = create_app(
        Settings(app_env="test", webhook_hmac_secret=_SECRET),
        db_pool=pg_pool,
    )
    now = str(int(time.time()))
    for bad_amount in ("0", "-10.00"):
        bad_body = _payload_bytes(amount=bad_amount)
        sig = compute_hmac_signature(secret=_SECRET, timestamp=now, raw_body=bad_body)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/v1/webhooks/charges",
                content=bad_body,
                headers={
                    "Content-Type": "application/json",
                    "X-LedgerGuard-Signature": sig,
                    "X-LedgerGuard-Timestamp": now,
                    "Idempotency-Key": f"bad-amt-{bad_amount}",
                },
            )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert isinstance(detail, list)
        assert any(err["loc"] == ["amount"] for err in detail)
