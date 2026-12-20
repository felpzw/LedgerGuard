from __future__ import annotations

import ast
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.domain.enums import GuardrailOutcome, GuardrailRejectCode, ReviewReasonCode
from app.domain.guardrails import evaluate_pre_llm_guardrails
from app.domain.models import ChargeWebhookPayload, PaymentDestination, VendorRecord


def _make_charge(
    *,
    amount: Decimal = Decimal("1200.00"),
    due_date: date = date(2026, 12, 30),
    pix_key: str = "billing@vendor.com",
) -> ChargeWebhookPayload:
    return ChargeWebhookPayload(
        external_event_id="evt-1234",
        vendor_id="vendor-01",
        vendor_name="Vendor Ltda",
        vendor_tax_id="12.345.678/0001-90",
        invoice_number="INV-2026-001",
        cost_center="CC-ENG",
        category="SAAS",
        amount=amount,
        currency="BRL",
        issue_date=date(2026, 12, 1),
        due_date=due_date,
        destination=PaymentDestination(method="PIX", pix_key=pix_key),
    )


def _make_vendor(
    *,
    status: str = "ACTIVE",
    denylisted: bool = False,
    pix_key: str = "billing@vendor.com",
    bank_updated_at: datetime = datetime(2026, 10, 1, tzinfo=UTC),
) -> VendorRecord:
    return VendorRecord(
        vendor_id="vendor-01",
        name="Vendor Ltda",
        tax_id="12.345.678/0001-90",
        status=status,  # type: ignore[arg-type]
        denylisted=denylisted,
        registered_destination=PaymentDestination(method="PIX", pix_key=pix_key),
        bank_updated_at=bank_updated_at,
    )


def test_pass_when_all_guardrails_satisfied() -> None:
    result = evaluate_pre_llm_guardrails(
        _make_charge(),
        vendor=_make_vendor(),
        is_duplicate_invoice=False,
        auto_approve_limit=Decimal("5000.00"),
        today=date(2026, 12, 20),
        now=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )
    assert result.overall_outcome == GuardrailOutcome.PASS
    assert result.findings == []


def test_duplicate_invoice_hard_rejects() -> None:
    result = evaluate_pre_llm_guardrails(
        _make_charge(),
        vendor=_make_vendor(),
        is_duplicate_invoice=True,
        auto_approve_limit=Decimal("5000.00"),
        today=date(2026, 12, 20),
        now=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )
    assert result.overall_outcome == GuardrailOutcome.HARD_REJECT
    assert any(f.code == GuardrailRejectCode.DUPLICATE_INVOICE for f in result.findings)


def test_blocked_vendor_hard_rejects_over_force_review() -> None:
    result = evaluate_pre_llm_guardrails(
        _make_charge(amount=Decimal("9999.00"), pix_key="evil@attacker.com"),
        vendor=_make_vendor(status="BLOCKED"),
        is_duplicate_invoice=False,
        auto_approve_limit=Decimal("5000.00"),
        today=date(2026, 12, 20),
        now=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )
    assert result.overall_outcome == GuardrailOutcome.HARD_REJECT
    assert any(f.code == GuardrailRejectCode.VENDOR_BLOCKED_OR_INACTIVE for f in result.findings)
    assert any(f.code == ReviewReasonCode.AMOUNT_ABOVE_AUTO_LIMIT for f in result.findings)


def test_pix_change_and_recent_update_force_review() -> None:
    res_mismatch = evaluate_pre_llm_guardrails(
        _make_charge(pix_key="new@vendor.com"),
        vendor=_make_vendor(pix_key="billing@vendor.com"),
        is_duplicate_invoice=False,
        auto_approve_limit=Decimal("5000.00"),
        today=date(2026, 12, 20),
        now=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )
    assert res_mismatch.overall_outcome == GuardrailOutcome.FORCE_REVIEW
    assert any(
        f.code == ReviewReasonCode.PIX_OR_BANK_CHANGE_DETECTED for f in res_mismatch.findings
    )

    res_recent = evaluate_pre_llm_guardrails(
        _make_charge(),
        vendor=_make_vendor(bank_updated_at=datetime(2026, 12, 18, tzinfo=UTC)),
        is_duplicate_invoice=False,
        auto_approve_limit=Decimal("5000.00"),
        today=date(2026, 12, 20),
        now=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )
    assert res_recent.overall_outcome == GuardrailOutcome.FORCE_REVIEW
    assert any(f.code == ReviewReasonCode.PIX_OR_BANK_CHANGE_DETECTED for f in res_recent.findings)


def test_amount_above_limit_and_due_date_anomaly_force_review() -> None:
    res_limit = evaluate_pre_llm_guardrails(
        _make_charge(amount=Decimal("5000.01")),
        vendor=_make_vendor(),
        is_duplicate_invoice=False,
        auto_approve_limit=Decimal("5000.00"),
        today=date(2026, 12, 20),
        now=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )
    assert res_limit.overall_outcome == GuardrailOutcome.FORCE_REVIEW
    assert any(f.code == ReviewReasonCode.AMOUNT_ABOVE_AUTO_LIMIT for f in res_limit.findings)

    res_far = evaluate_pre_llm_guardrails(
        _make_charge(due_date=date(2026, 12, 20) + timedelta(days=91)),
        vendor=_make_vendor(),
        is_duplicate_invoice=False,
        auto_approve_limit=Decimal("5000.00"),
        today=date(2026, 12, 20),
        now=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )
    assert res_far.overall_outcome == GuardrailOutcome.FORCE_REVIEW
    assert any(f.code == ReviewReasonCode.RISK_ANOMALY_FLAGGED for f in res_far.findings)


def test_charge_rejects_more_than_two_decimals_and_extra_fields() -> None:
    with pytest.raises(ValidationError):
        _make_charge(amount=Decimal("10.123"))

    with pytest.raises(ValidationError):
        ChargeWebhookPayload.model_validate(
            {
                **_make_charge().model_dump(),
                "unexpected": "value",
            }
        )


def test_domain_layer_has_zero_framework_imports() -> None:
    forbidden = {"fastapi", "langgraph", "langchain", "langchain_core", "psycopg", "httpx"}
    domain_dir = Path(__file__).resolve().parents[2] / "app" / "domain"
    for py_file in domain_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, (
                        f"Forbidden import {alias.name} in {py_file.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden, (
                    f"Forbidden import {node.module} in {py_file.name}"
                )
