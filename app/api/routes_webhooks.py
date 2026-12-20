from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, ValidationError

from app.adapters.postgres_repo import IdempotencyPayloadConflictError
from app.api.security import WebhookAuthError, verify_hmac_request
from app.config import Settings
from app.domain.models import AuditEventRecord, ChargeWebhookPayload
from app.domain.ports import PaymentRepositoryPort

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])


class ChargeWebhookAcceptedResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str = "accepted"
    payment_run_id: str
    thread_id: str
    duplicate: bool


@router.post(
    "/charges",
    response_model=ChargeWebhookAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def ingest_charge_webhook(
    request: Request,
    x_ledgerguard_signature: str | None = Header(default=None),
    x_ledgerguard_timestamp: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> ChargeWebhookAcceptedResponse:
    settings: Settings = request.app.state.settings
    raw_body = await request.body()

    try:
        verify_hmac_request(
            secret=settings.webhook_hmac_secret,
            signature_header=x_ledgerguard_signature,
            timestamp_header=x_ledgerguard_timestamp,
            raw_body=raw_body,
            max_skew_seconds=settings.webhook_max_timestamp_skew_seconds,
        )
    except WebhookAuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc

    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing Idempotency-Key header",
        )

    try:
        charge = ChargeWebhookPayload.model_validate_json(raw_body)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=json.loads(exc.json()),
        ) from exc

    repo: PaymentRepositoryPort | None = getattr(request.app.state, "payment_repo", None)
    if repo is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment repository not configured",
        )

    payload_sha256 = hashlib.sha256(raw_body).hexdigest()

    try:
        result = await repo.create_payment_run_with_job(
            ingestion_idempotency_key=idempotency_key.strip(),
            payload_sha256=payload_sha256,
            charge=charge,
        )
    except IdempotencyPayloadConflictError as exc:
        existing = await repo.get_payment_run(exc.existing_payment_run_id)
        if existing is not None:
            await repo.append_audit_event(
                AuditEventRecord(
                    payment_run_id=existing.id,
                    thread_id=existing.thread_id,
                    event_type="IDEMPOTENCY_PAYLOAD_CONFLICT",
                    actor_type="SYSTEM",
                    actor_id="webhook-api",
                    decision_snapshot={
                        "ingestion_idempotency_key": idempotency_key.strip(),
                        "existing_payload_sha256": existing.payload_sha256,
                        "received_payload_sha256": payload_sha256,
                    },
                )
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key already used with a different payload",
        ) from exc

    return ChargeWebhookAcceptedResponse(
        payment_run_id=str(result.payment_run.id),
        thread_id=result.payment_run.thread_id,
        duplicate=not result.created,
    )
