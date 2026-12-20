from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, date, datetime
from decimal import Decimal

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from app.adapters.postgres_queue import PostgresTaskQueue
from app.adapters.postgres_repo import (
    IdempotencyPayloadConflictError,
    PostgresPaymentRepository,
)
from app.domain.enums import PaymentStatus
from app.domain.models import (
    AuditEventRecord,
    ChargeWebhookPayload,
    PaymentDestination,
    VendorRecord,
)


def _sample_charge(
    invoice: str = "INV-001", amount: Decimal = Decimal("500.00")
) -> ChargeWebhookPayload:
    return ChargeWebhookPayload(
        external_event_id=f"evt-{invoice}",
        vendor_id="vendor-01",
        vendor_name="Vendor Ltda",
        vendor_tax_id="12.345.678/0001-90",
        invoice_number=invoice,
        cost_center="CC-IT",
        category="CLOUD",
        amount=amount,
        currency="BRL",
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 30),
        destination=PaymentDestination(method="PIX", pix_key="billing@vendor.com"),
    )


def _sha(charge: ChargeWebhookPayload) -> str:
    return hashlib.sha256(charge.model_dump_json().encode("utf-8")).hexdigest()


async def test_dual_idempotency_and_payload_conflict(pg_pool: AsyncConnectionPool) -> None:
    repo = PostgresPaymentRepository(pg_pool)
    charge = _sample_charge()
    digest = _sha(charge)

    first = await repo.create_payment_run_with_job(
        ingestion_idempotency_key="idem-key-1",
        payload_sha256=digest,
        charge=charge,
    )
    assert first.created is True
    assert first.payment_run.status == PaymentStatus.RECEIVED

    duplicate = await repo.create_payment_run_with_job(
        ingestion_idempotency_key="idem-key-1",
        payload_sha256=digest,
        charge=charge,
    )
    assert duplicate.created is False
    assert duplicate.payment_run.id == first.payment_run.id

    mutated = _sample_charge(amount=Decimal("999.99"))
    with pytest.raises(IdempotencyPayloadConflictError):
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="idem-key-1",
            payload_sha256=_sha(mutated),
            charge=mutated,
        )


async def test_audit_events_are_strictly_append_only(pg_pool: AsyncConnectionPool) -> None:
    repo = PostgresPaymentRepository(pg_pool)
    charge = _sample_charge()
    created = await repo.create_payment_run_with_job(
        ingestion_idempotency_key="idem-audit-1",
        payload_sha256=_sha(charge),
        charge=charge,
    )
    seq = await repo.append_audit_event(
        AuditEventRecord(
            payment_run_id=created.payment_run.id,
            thread_id=created.payment_run.thread_id,
            event_type="TEST_EVENT",
            actor_type="SYSTEM",
            actor_id="test",
            decision_snapshot={"ok": True},
        )
    )
    assert seq > 0

    async with pg_pool.connection() as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            await conn.execute(
                "UPDATE audit_events SET event_type = 'TAMPERED' WHERE seq = %s",
                (seq,),
            )
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            await conn.execute("DELETE FROM audit_events WHERE seq = %s", (seq,))


async def test_single_use_hitl_token_and_vendor_roundtrip(pg_pool: AsyncConnectionPool) -> None:
    repo = PostgresPaymentRepository(pg_pool)
    vendor = VendorRecord(
        vendor_id="vendor-01",
        name="Vendor Ltda",
        tax_id="12.345.678/0001-90",
        status="ACTIVE",
        registered_destination=PaymentDestination(method="PIX", pix_key="billing@vendor.com"),
        bank_updated_at=datetime(2026, 10, 1, tzinfo=UTC),
    )
    await repo.upsert_vendor(vendor)
    loaded = await repo.get_vendor("vendor-01")
    assert loaded is not None
    assert loaded.vendor_id == "vendor-01"

    charge = _sample_charge()
    run = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="idem-tok-1",
            payload_sha256=_sha(charge),
            charge=charge,
        )
    ).payment_run
    token = await repo.create_hitl_token(
        payment_run_id=run.id, thread_id=run.thread_id, ttl_seconds=3600
    )
    assert len(token.encode("utf-8")) <= 32

    res1, res2 = await asyncio.gather(
        repo.consume_hitl_token(token=token, action="APPROVE", consumed_by="u1"),
        repo.consume_hitl_token(token=token, action="APPROVE", consumed_by="u2"),
    )
    consumed_results = [r for r in (res1, res2) if r is not None]
    assert len(consumed_results) == 1


async def test_skip_locked_queue_prevents_double_claim_and_supports_dlq(
    pg_pool: AsyncConnectionPool,
) -> None:
    queue = PostgresTaskQueue(pg_pool)
    for i in range(6):
        await queue.enqueue(
            job_type="PROCESS_CHARGE",
            payload={"idx": i},
            max_attempts=2,
        )

    batch_a, batch_b = await asyncio.gather(
        queue.dequeue_batch(limit=4),
        queue.dequeue_batch(limit=4),
    )
    ids_a = {j.id for j in batch_a}
    ids_b = {j.id for j in batch_b}
    assert ids_a.isdisjoint(ids_b)
    assert len(ids_a | ids_b) == 6

    target = batch_a[0]
    await queue.nack(target.id, error="transient error")
    # Force immediate retry availability to validate transition to DEAD_LETTER
    async with pg_pool.connection() as conn:
        await conn.execute(
            "UPDATE async_jobs SET available_at = NOW() WHERE id = %s", (target.id,)
        )
    retried = await queue.dequeue_batch(limit=1)
    assert len(retried) == 1
    assert retried[0].id == target.id
    assert retried[0].attempts == 2

    await queue.nack(target.id, error="permanent error")
    async with pg_pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT status FROM async_jobs WHERE id = %s", (target.id,))
        row = await cur.fetchone()
        assert row is not None
        assert row["status"] == "DEAD_LETTER"
