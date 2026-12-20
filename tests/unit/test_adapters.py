from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

import httpx
import pytest

from app.adapters.erp_adapter import InMemoryIdempotentErpAdapter
from app.adapters.slack_adapter import format_slack_block_kit
from app.adapters.telegram_adapter import (
    TELEGRAM_MAX_CALLBACK_BYTES,
    build_callback_data,
    format_telegram_payload,
)
from app.config import Settings
from app.domain.enums import ReviewReasonCode
from app.domain.masking import mask_sensitive_fields
from app.domain.models import ChargeWebhookPayload, PaymentDestination
from app.domain.ports import AsyncJobRecord, HitlAlertPayload
from app.main import create_app


class _FakeQueue:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, dict[str, object]]] = []

    async def enqueue(
        self,
        *,
        job_type: Literal["PROCESS_CHARGE", "RESUME_HITL"],
        payload: dict[str, object],
        max_attempts: int = 5,
    ) -> UUID:
        self.enqueued.append((job_type, payload))
        return uuid4()

    async def dequeue_batch(self, *, limit: int = 10) -> list[AsyncJobRecord]:
        return []

    async def ack(self, job_id: UUID) -> None:
        return None

    async def nack(self, job_id: UUID, *, error: str) -> None:
        return None


def _make_charge() -> ChargeWebhookPayload:
    return ChargeWebhookPayload(
        external_event_id="evt-adapter-001",
        vendor_id="v-1",
        vendor_name="Acme Corp",
        vendor_tax_id="12.345.678/0001-90",
        invoice_number="INV-900",
        cost_center="CC-FIN",
        category="SAAS",
        amount=Decimal("6500.00"),
        currency="BRL",
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 30),
        destination=PaymentDestination(
            method="PIX",
            pix_key="financeiro@empresa.com.br",
            iban="BR1800360305000010009795493P1",
        ),
    )


async def test_erp_adapter_idempotency() -> None:
    erp = InMemoryIdempotentErpAdapter()
    charge = _make_charge()

    r1 = await erp.execute_payment(idempotency_key="exec-key-abc", charge=charge)
    r2 = await erp.execute_payment(idempotency_key="exec-key-abc", charge=charge)

    assert r1.status == "EXECUTED"
    assert r1 == r2
    assert erp.execution_count == 1


def test_telegram_and_slack_never_leak_raw_pii_and_respect_callback_limit() -> None:
    charge = _make_charge()
    token = secrets.token_urlsafe(16)
    alert = HitlAlertPayload(
        payment_run_id="run-123",
        thread_id="thread-123",
        action_token=token,
        masked_summary=mask_sensitive_fields(charge),
        reasons=[ReviewReasonCode.AMOUNT_ABOVE_AUTO_LIMIT],
        risk_score=65,
        cited_clause_ids=["POL-FIN-001#CL-4.2"],
        rationale=(
            "Vendor 12.345.678/0001-90 and CPF 123.456.789-01 "
            "requested pix financeiro@empresa.com.br iban BR1800360305000010009795493P1"
        ),
    )

    tg_payload = json.dumps(format_telegram_payload("12345", alert))
    slack_payload = json.dumps(format_slack_block_kit("C12345", alert))

    for serialized in (tg_payload, slack_payload):
        assert "12.345.678/0001-90" not in serialized
        assert "123.456.789-01" not in serialized
        assert "financeiro@empresa.com.br" not in serialized
        assert "BR1800360305000010009795493P1" not in serialized

    cb_approve = build_callback_data("approve", token)
    cb_reject = build_callback_data("reject", token)
    assert len(cb_approve.encode("utf-8")) <= TELEGRAM_MAX_CALLBACK_BYTES
    assert len(cb_reject.encode("utf-8")) <= TELEGRAM_MAX_CALLBACK_BYTES

    with pytest.raises(ValueError, match="64 bytes"):
        build_callback_data("approve", "x" * 60)


async def test_telegram_and_slack_webhook_routes_enqueue_resume_hitl() -> None:
    queue = _FakeQueue()
    settings = Settings(
        app_env="test",
        telegram_webhook_secret="tg-secret",
        slack_signing_secret="slack-secret",
    )
    app = create_app(settings, task_queue=queue)
    token = secrets.token_urlsafe(16)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Telegram bad secret -> 401
        bad_tg = await client.post(
            "/v1/webhooks/telegram",
            json={"callback_query": {"data": f"act:approve:{token}", "from": {"id": 42}}},
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
        assert bad_tg.status_code == 401

        # Telegram valid -> 202
        ok_tg = await client.post(
            "/v1/webhooks/telegram",
            json={
                "callback_query": {
                    "data": f"act:approve:{token}",
                    "from": {"id": 42, "username": "cfo"},
                }
            },
            headers={"X-Telegram-Bot-Api-Secret-Token": "tg-secret"},
        )
        assert ok_tg.status_code == 202

        # Slack valid -> 202
        ts = str(int(time.time()))
        raw_slack = json.dumps(
            {
                "actions": [{"value": f"act:reject:{token}"}],
                "user": {"id": "U99", "name": "controller"},
            }
        ).encode("utf-8")
        digest = hmac.new(
            b"slack-secret", f"v0:{ts}:".encode() + raw_slack, hashlib.sha256
        ).hexdigest()
        ok_slack = await client.post(
            "/v1/webhooks/slack",
            content=raw_slack,
            headers={
                "Content-Type": "application/json",
                "X-Slack-Request-Timestamp": ts,
                "X-Slack-Signature": f"v0={digest}",
            },
        )
        assert ok_slack.status_code == 202

    assert len(queue.enqueued) == 2
    assert queue.enqueued[0][0] == "RESUME_HITL"
    assert queue.enqueued[1][0] == "RESUME_HITL"
