from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal, cast
from uuid import UUID, uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.domain.enums import PaymentStatus
from app.domain.models import (
    AuditEventRecord,
    ChargeWebhookPayload,
    PaymentDestination,
    VendorRecord,
)
from app.domain.ports import (
    CreatePaymentRunResult,
    HitlTokenRecord,
    PaymentRunRecord,
)


class IdempotencyPayloadConflictError(Exception):
    """Raised when an Idempotency-Key is reused with a different payload hash."""

    def __init__(self, ingestion_key: str, existing_payment_run_id: UUID) -> None:
        super().__init__(f"Idempotency-Key '{ingestion_key}' reused with conflicting payload")
        self.ingestion_key = ingestion_key
        self.existing_payment_run_id = existing_payment_run_id


def _row_to_payment_run(row: dict[str, object]) -> PaymentRunRecord:
    raw_payload = row["payload_json"]
    if isinstance(raw_payload, str):
        payload = ChargeWebhookPayload.model_validate_json(raw_payload)
    else:
        payload = ChargeWebhookPayload.model_validate(raw_payload)

    return PaymentRunRecord(
        id=cast(UUID, row["id"]),
        thread_id=str(row["thread_id"]),
        ingestion_idempotency_key=str(row["ingestion_idempotency_key"]),
        execution_idempotency_key=str(row["execution_idempotency_key"]),
        external_event_id=str(row["external_event_id"]),
        vendor_id=str(row["vendor_id"]),
        invoice_number=str(row["invoice_number"]),
        amount_cents=int(cast(int, row["amount_cents"])),
        currency=str(row["currency"]).strip(),
        status=PaymentStatus(str(row["status"])),
        fail_closed_reason=(
            str(row["fail_closed_reason"]) if row["fail_closed_reason"] is not None else None
        ),
        erp_transaction_id=(
            str(row["erp_transaction_id"]) if row["erp_transaction_id"] is not None else None
        ),
        payload_sha256=str(row["payload_sha256"]),
        payload=payload,
        created_at=cast(datetime, row["created_at"]),
        updated_at=cast(datetime, row["updated_at"]),
    )


def _row_to_hitl_token(row: dict[str, object]) -> HitlTokenRecord:
    consumed_action_raw = row.get("consumed_action")
    consumed_action: Literal["APPROVE", "REJECT"] | None = None
    if consumed_action_raw == "APPROVE":
        consumed_action = "APPROVE"
    elif consumed_action_raw == "REJECT":
        consumed_action = "REJECT"

    return HitlTokenRecord(
        token=str(row["token"]),
        payment_run_id=cast(UUID, row["payment_run_id"]),
        thread_id=str(row["thread_id"]),
        expires_at=cast(datetime, row["expires_at"]),
        consumed_at=cast(datetime | None, row.get("consumed_at")),
        consumed_by=(str(row["consumed_by"]) if row.get("consumed_by") is not None else None),
        consumed_action=consumed_action,
    )


class PostgresPaymentRepository:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def create_payment_run_with_job(
        self,
        *,
        ingestion_idempotency_key: str,
        payload_sha256: str,
        charge: ChargeWebhookPayload,
    ) -> CreatePaymentRunResult:
        run_id = uuid4()
        thread_id = f"charge-{run_id}"
        execution_key = f"exec-{run_id}"
        payload_dump = json.loads(charge.model_dump_json())

        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                """
                INSERT INTO payment_runs (
                    id,
                    thread_id,
                    ingestion_idempotency_key,
                    execution_idempotency_key,
                    external_event_id,
                    vendor_id,
                    invoice_number,
                    amount_cents,
                    currency,
                    status,
                    payload_sha256,
                    payload_json
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                ON CONFLICT (ingestion_idempotency_key) DO NOTHING
                RETURNING *
                """,
                (
                    run_id,
                    thread_id,
                    ingestion_idempotency_key,
                    execution_key,
                    charge.external_event_id,
                    charge.vendor_id,
                    charge.invoice_number,
                    charge.amount_cents,
                    charge.currency,
                    PaymentStatus.RECEIVED.value,
                    payload_sha256,
                    Jsonb(payload_dump),
                ),
            )
            inserted = await cur.fetchone()
            if inserted is not None:
                await cur.execute(
                    """
                    INSERT INTO async_jobs (job_type, payload)
                    VALUES (%s, %s)
                    """,
                    (
                        "PROCESS_CHARGE",
                        Jsonb(
                            {
                                "payment_run_id": str(run_id),
                                "thread_id": thread_id,
                            }
                        ),
                    ),
                )
                await cur.execute(
                    """
                    INSERT INTO audit_events (
                        payment_run_id,
                        thread_id,
                        event_type,
                        actor_type,
                        actor_id,
                        decision_snapshot
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        run_id,
                        thread_id,
                        "CHARGE_RECEIVED",
                        "SYSTEM",
                        "webhook-api",
                        Jsonb(
                            {
                                "ingestion_idempotency_key": ingestion_idempotency_key,
                                "payload_sha256": payload_sha256,
                                "vendor_id": charge.vendor_id,
                                "amount_cents": charge.amount_cents,
                                "currency": charge.currency,
                            }
                        ),
                    ),
                )
                return CreatePaymentRunResult(
                    payment_run=_row_to_payment_run(inserted),
                    created=True,
                )

            await cur.execute(
                "SELECT * FROM payment_runs WHERE ingestion_idempotency_key = %s",
                (ingestion_idempotency_key,),
            )
            existing = await cur.fetchone()
            if existing is None:
                raise RuntimeError(
                    f"Failed to retrieve existing payment_run for key "
                    f"{ingestion_idempotency_key}"
                )
            existing_record = _row_to_payment_run(existing)
            if existing_record.payload_sha256 != payload_sha256:
                raise IdempotencyPayloadConflictError(
                    ingestion_idempotency_key, existing_record.id
                )
            return CreatePaymentRunResult(payment_run=existing_record, created=False)

    async def get_payment_run(self, payment_run_id: UUID) -> PaymentRunRecord | None:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT * FROM payment_runs WHERE id = %s", (payment_run_id,))
            row = await cur.fetchone()
            return _row_to_payment_run(row) if row is not None else None

    async def get_payment_run_by_thread(self, thread_id: str) -> PaymentRunRecord | None:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT * FROM payment_runs WHERE thread_id = %s", (thread_id,))
            row = await cur.fetchone()
            return _row_to_payment_run(row) if row is not None else None

    async def update_payment_status(
        self,
        payment_run_id: UUID,
        status: PaymentStatus,
        *,
        fail_closed_reason: str | None = None,
        erp_transaction_id: str | None = None,
    ) -> None:
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE payment_runs
                SET status = %s,
                    fail_closed_reason = COALESCE(%s, fail_closed_reason),
                    erp_transaction_id = COALESCE(%s, erp_transaction_id),
                    updated_at = NOW()
                WHERE id = %s
                """,
                (status.value, fail_closed_reason, erp_transaction_id, payment_run_id),
            )

    async def has_active_duplicate_invoice(
        self,
        vendor_id: str,
        invoice_number: str,
        *,
        exclude_payment_run_id: UUID | None = None,
    ) -> bool:
        async with self._pool.connection() as conn, conn.cursor() as cur:
            if exclude_payment_run_id is not None:
                await cur.execute(
                    """
                        SELECT 1
                        FROM payment_runs
                        WHERE vendor_id = %s
                          AND invoice_number = %s
                          AND id <> %s
                          AND status NOT IN ('REJECTED_BY_GUARDRAIL', 'REJECTED_BY_HUMAN')
                        LIMIT 1
                        """,
                    (vendor_id, invoice_number, exclude_payment_run_id),
                )
            else:
                await cur.execute(
                    """
                        SELECT 1
                        FROM payment_runs
                        WHERE vendor_id = %s
                          AND invoice_number = %s
                          AND status NOT IN ('REJECTED_BY_GUARDRAIL', 'REJECTED_BY_HUMAN')
                        LIMIT 1
                        """,
                    (vendor_id, invoice_number),
                )
            return await cur.fetchone() is not None

    async def upsert_vendor(self, vendor: VendorRecord) -> None:
        dest = vendor.registered_destination
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO vendors (
                    vendor_id,
                    name,
                    tax_id,
                    status,
                    denylisted,
                    payment_method,
                    pix_key,
                    iban,
                    bank_code,
                    branch,
                    account_number,
                    bank_updated_at,
                    updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW()
                )
                ON CONFLICT (vendor_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    tax_id = EXCLUDED.tax_id,
                    status = EXCLUDED.status,
                    denylisted = EXCLUDED.denylisted,
                    payment_method = EXCLUDED.payment_method,
                    pix_key = EXCLUDED.pix_key,
                    iban = EXCLUDED.iban,
                    bank_code = EXCLUDED.bank_code,
                    branch = EXCLUDED.branch,
                    account_number = EXCLUDED.account_number,
                    bank_updated_at = EXCLUDED.bank_updated_at,
                    updated_at = NOW()
                """,
                (
                    vendor.vendor_id,
                    vendor.name,
                    vendor.tax_id,
                    vendor.status,
                    vendor.denylisted,
                    dest.method,
                    dest.pix_key,
                    dest.iban,
                    dest.bank_code,
                    dest.branch,
                    dest.account_number,
                    vendor.bank_updated_at,
                ),
            )

    async def get_vendor(self, vendor_id: str) -> VendorRecord | None:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT * FROM vendors WHERE vendor_id = %s", (vendor_id,))
            row = await cur.fetchone()
            if row is None:
                return None
            return VendorRecord(
                vendor_id=str(row["vendor_id"]),
                name=str(row["name"]),
                tax_id=str(row["tax_id"]),
                status=cast(Literal["ACTIVE", "BLOCKED", "INACTIVE"], row["status"]),
                denylisted=bool(row["denylisted"]),
                registered_destination=PaymentDestination(
                    method=cast(Literal["PIX", "TED", "IBAN"], row["payment_method"]),
                    pix_key=str(row["pix_key"]) if row["pix_key"] is not None else None,
                    iban=str(row["iban"]) if row["iban"] is not None else None,
                    bank_code=str(row["bank_code"]) if row["bank_code"] is not None else None,
                    branch=str(row["branch"]) if row["branch"] is not None else None,
                    account_number=(
                        str(row["account_number"]) if row["account_number"] is not None else None
                    ),
                ),
                bank_updated_at=cast(datetime, row["bank_updated_at"]),
            )

    async def create_hitl_token(
        self,
        *,
        payment_run_id: UUID,
        thread_id: str,
        ttl_seconds: int = 86400,
    ) -> str:
        # 16 random bytes -> 22 urlsafe chars (<= 32 bytes for Telegram callback_data <= 64 bytes)
        token = secrets.token_urlsafe(16)
        expires_at = datetime.now(tz=UTC) + timedelta(seconds=ttl_seconds)
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO hitl_action_tokens (
                    token, payment_run_id, thread_id, expires_at
                ) VALUES (%s, %s, %s, %s)
                """,
                (token, payment_run_id, thread_id, expires_at),
            )
        return token

    async def get_hitl_token(self, token: str) -> HitlTokenRecord | None:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT * FROM hitl_action_tokens WHERE token = %s", (token,))
            row = await cur.fetchone()
            return _row_to_hitl_token(row) if row is not None else None

    async def consume_hitl_token(
        self,
        *,
        token: str,
        action: Literal["APPROVE", "REJECT"],
        consumed_by: str,
    ) -> HitlTokenRecord | None:
        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                """
                UPDATE hitl_action_tokens
                SET consumed_at = NOW(),
                    consumed_by = %s,
                    consumed_action = %s
                WHERE token = %s
                  AND consumed_at IS NULL
                  AND expires_at > NOW()
                RETURNING *
                """,
                (consumed_by, action, token),
            )
            row = await cur.fetchone()
            return _row_to_hitl_token(row) if row is not None else None

    async def append_audit_event(self, event: AuditEventRecord) -> int:
        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                """
                INSERT INTO audit_events (
                    payment_run_id,
                    thread_id,
                    event_type,
                    actor_type,
                    actor_id,
                    decision_snapshot
                ) VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING seq
                """,
                (
                    event.payment_run_id,
                    event.thread_id,
                    event.event_type,
                    event.actor_type,
                    event.actor_id,
                    Jsonb(event.decision_snapshot),
                ),
            )
            row = await cur.fetchone()
            if row is None:
                raise RuntimeError("Failed to insert audit event")
            return int(cast(int, row["seq"]))

    async def list_audit_events(self, payment_run_id: UUID) -> list[dict[str, object]]:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT seq, payment_run_id, thread_id, event_type,
                       actor_type, actor_id, decision_snapshot, created_at
                FROM audit_events
                WHERE payment_run_id = %s
                ORDER BY seq ASC
                """,
                (payment_run_id,),
            )
            return list(await cur.fetchall())

    @asynccontextmanager
    async def acquire_thread_lock(self, thread_id: str) -> AsyncIterator[None]:
        async with self._pool.connection() as conn, conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (thread_id,),
                )
            yield
