from __future__ import annotations

from uuid import uuid4

import httpx

from app.domain.models import ChargeWebhookPayload
from app.domain.ports import ErpPaymentReceipt


class ErpHttpAdapter:
    """HTTP adapter for idempotent ERP payment execution."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout_seconds: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        self._client = client

    async def execute_payment(
        self,
        *,
        idempotency_key: str,
        charge: ChargeWebhookPayload,
    ) -> ErpPaymentReceipt:
        payload = {
            "vendor_id": charge.vendor_id,
            "invoice_number": charge.invoice_number,
            "amount_cents": charge.amount_cents,
            "currency": charge.currency,
            "due_date": charge.due_date.isoformat(),
            "cost_center": charge.cost_center,
            "destination": charge.destination.model_dump(mode="json", exclude_none=True),
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Idempotency-Key": idempotency_key,
            "Content-Type": "application/json",
        }
        url = f"{self._base_url}/v1/payments"

        if self._client is not None:
            resp = await self._client.post(
                url, json=payload, headers=headers, timeout=self._timeout_seconds
            )
        else:
            async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                resp = await client.post(url, json=payload, headers=headers)

        if resp.status_code >= 400:
            return ErpPaymentReceipt(
                erp_transaction_id=f"failed-{idempotency_key}",
                idempotency_key=idempotency_key,
                amount_cents=charge.amount_cents,
                currency=charge.currency,
                status="FAILED",
                error_message=f"ERP returned HTTP {resp.status_code}: {resp.text[:200]}",
            )

        data = resp.json()
        tx_id = str(data.get("transaction_id") or data.get("erp_transaction_id") or uuid4())
        return ErpPaymentReceipt(
            erp_transaction_id=tx_id,
            idempotency_key=idempotency_key,
            amount_cents=charge.amount_cents,
            currency=charge.currency,
            status="EXECUTED",
        )


class InMemoryIdempotentErpAdapter:
    """Deterministic idempotent ERP double for tests and local runs."""

    def __init__(self, *, should_fail: bool = False) -> None:
        self._should_fail = should_fail
        self._receipts: dict[str, ErpPaymentReceipt] = {}
        self.execution_count: int = 0
        self.executed_keys: list[str] = []

    async def execute_payment(
        self,
        *,
        idempotency_key: str,
        charge: ChargeWebhookPayload,
    ) -> ErpPaymentReceipt:
        existing = self._receipts.get(idempotency_key)
        if existing is not None:
            return existing

        self.execution_count += 1
        self.executed_keys.append(idempotency_key)

        if self._should_fail:
            receipt = ErpPaymentReceipt(
                erp_transaction_id=f"erp-fail-{self.execution_count}",
                idempotency_key=idempotency_key,
                amount_cents=charge.amount_cents,
                currency=charge.currency,
                status="FAILED",
                error_message="Simulated ERP rejection",
            )
        else:
            receipt = ErpPaymentReceipt(
                erp_transaction_id=f"erp-tx-{idempotency_key[:16]}",
                idempotency_key=idempotency_key,
                amount_cents=charge.amount_cents,
                currency=charge.currency,
                status="EXECUTED",
            )
        self._receipts[idempotency_key] = receipt
        return receipt
