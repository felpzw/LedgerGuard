from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.enums import PaymentStatus, ReviewReasonCode
from app.domain.models import (
    AgentRiskAssessment,
    AuditEventRecord,
    ChargeWebhookPayload,
    VendorRecord,
)


class PaymentRunRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    thread_id: str
    ingestion_idempotency_key: str
    execution_idempotency_key: str
    external_event_id: str
    vendor_id: str
    invoice_number: str
    amount_cents: int
    currency: str
    status: PaymentStatus
    fail_closed_reason: str | None = None
    erp_transaction_id: str | None = None
    payload_sha256: str
    payload: ChargeWebhookPayload
    created_at: datetime
    updated_at: datetime


class HitlTokenRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    token: str
    payment_run_id: UUID
    thread_id: str
    expires_at: datetime
    consumed_at: datetime | None = None
    consumed_by: str | None = None
    consumed_action: Literal["APPROVE", "REJECT"] | None = None


class AsyncJobRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    job_type: Literal["PROCESS_CHARGE", "RESUME_HITL"]
    payload: dict[str, object]
    status: Literal["PENDING", "PROCESSING", "DONE", "DEAD_LETTER"]
    attempts: int
    max_attempts: int
    available_at: datetime
    last_error: str | None = None


class PolicyChunkDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_code: str
    clause_id: str
    version: str
    status: Literal["ACTIVE", "SUPERSEDED", "REVOKED"]
    effective_from: date
    effective_to: date | None = None
    content: str
    similarity: float = Field(ge=0.0, le=1.0)
    metadata: dict[str, object] = Field(default_factory=dict)


class HitlAlertPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    payment_run_id: str
    thread_id: str
    action_token: str
    masked_summary: dict[str, str]
    reasons: list[ReviewReasonCode]
    risk_score: int | None = None
    cited_clause_ids: list[str] = Field(default_factory=list)
    rationale: str | None = None


class ErpPaymentReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    erp_transaction_id: str
    idempotency_key: str
    amount_cents: int
    currency: str
    status: Literal["EXECUTED", "FAILED"]
    error_message: str | None = None


class CreatePaymentRunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    payment_run: PaymentRunRecord
    created: bool


class PaymentRepositoryPort(Protocol):
    async def create_payment_run_with_job(
        self,
        *,
        ingestion_idempotency_key: str,
        payload_sha256: str,
        charge: ChargeWebhookPayload,
    ) -> CreatePaymentRunResult: ...

    async def get_payment_run(self, payment_run_id: UUID) -> PaymentRunRecord | None: ...

    async def get_payment_run_by_thread(self, thread_id: str) -> PaymentRunRecord | None: ...

    async def update_payment_status(
        self,
        payment_run_id: UUID,
        status: PaymentStatus,
        *,
        fail_closed_reason: str | None = None,
        erp_transaction_id: str | None = None,
    ) -> None: ...

    async def has_active_duplicate_invoice(
        self,
        vendor_id: str,
        invoice_number: str,
        *,
        exclude_payment_run_id: UUID | None = None,
    ) -> bool: ...

    async def get_vendor(self, vendor_id: str) -> VendorRecord | None: ...

    async def create_hitl_token(
        self,
        *,
        payment_run_id: UUID,
        thread_id: str,
        ttl_seconds: int = 86400,
    ) -> str: ...

    async def get_hitl_token(self, token: str) -> HitlTokenRecord | None: ...

    async def consume_hitl_token(
        self,
        *,
        token: str,
        action: Literal["APPROVE", "REJECT"],
        consumed_by: str,
    ) -> HitlTokenRecord | None: ...

    async def append_audit_event(self, event: AuditEventRecord) -> int: ...

    def acquire_thread_lock(self, thread_id: str) -> AbstractAsyncContextManager[None]: ...


class PolicyRetrieverPort(Protocol):
    async def retrieve_active(
        self,
        *,
        query_text: str,
        ref_date: date,
        category: str | None = None,
        cost_center: str | None = None,
        top_k: int = 5,
        min_similarity: float = 0.65,
    ) -> list[PolicyChunkDTO]: ...


class ErpPaymentPort(Protocol):
    async def execute_payment(
        self,
        *,
        idempotency_key: str,
        charge: ChargeWebhookPayload,
    ) -> ErpPaymentReceipt: ...


class HitlNotifierPort(Protocol):
    async def send_review_alert(self, alert: HitlAlertPayload) -> str: ...


class HitlFeedbackPort(Protocol):
    async def send_callback_feedback(
        self,
        *,
        channel: Literal["TELEGRAM", "SLACK"],
        callback_id: str,
        text: str,
    ) -> None: ...


class TaskQueuePort(Protocol):
    async def enqueue(
        self,
        *,
        job_type: Literal["PROCESS_CHARGE", "RESUME_HITL"],
        payload: dict[str, object],
        max_attempts: int = 5,
    ) -> UUID: ...

    async def dequeue_batch(self, *, limit: int = 10) -> list[AsyncJobRecord]: ...

    async def ack(self, job_id: UUID) -> None: ...

    async def nack(self, job_id: UUID, *, error: str) -> None: ...


class RiskEvaluatorPort(Protocol):
    async def evaluate(
        self,
        *,
        masked_summary: dict[str, str],
        policies: Sequence[PolicyChunkDTO],
    ) -> AgentRiskAssessment: ...


__all__ = [
    "AsyncIterator",
    "AsyncJobRecord",
    "CreatePaymentRunResult",
    "ErpPaymentPort",
    "ErpPaymentReceipt",
    "HitlAlertPayload",
    "HitlFeedbackPort",
    "HitlNotifierPort",
    "HitlTokenRecord",
    "PaymentRepositoryPort",
    "PaymentRunRecord",
    "PolicyChunkDTO",
    "PolicyRetrieverPort",
    "RiskEvaluatorPort",
    "TaskQueuePort",
]
