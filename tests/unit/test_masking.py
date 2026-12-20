from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.domain.masking import (
    collect_raw_pii_values,
    mask_cnpj,
    mask_cpf,
    mask_iban_or_account,
    mask_pix_key,
    mask_sensitive_fields,
    mask_tax_id,
    sanitize_text_for_pii,
)
from app.domain.models import ChargeWebhookPayload, PaymentDestination


def test_mask_cpf_and_cnpj_formats() -> None:
    assert mask_cpf("123.456.789-01") == "***.456.789-**"
    assert mask_cpf("12345678901") == "***.456.789-**"
    assert mask_cnpj("12.345.678/0001-90") == "**.345.678/0001-**"
    assert mask_tax_id("12345678901") == "***.456.789-**"
    assert mask_tax_id("12345678000190") == "**.345.678/0001-**"


def test_mask_pix_variants() -> None:
    assert mask_pix_key("financeiro@empresa.com.br") == "fi***@empresa.com.br"
    assert mask_pix_key("+5544999887766") == "+55*******7766"
    assert (
        mask_pix_key("a1b2c3d4-e5f6-7890-abcd-ef1234567890")
        == "a1b2****-****-****-****-********7890"
    )
    assert mask_pix_key("123.456.789-01") == "***.456.789-**"
    assert mask_pix_key("12.345.678/0001-90") == "**.345.678/0001-**"


def test_mask_iban() -> None:
    masked = mask_iban_or_account("BR1800360305000010009795493P1")
    assert masked.startswith("BR18")
    assert masked.endswith("93P1")
    assert "003603050000100097954" not in masked


def test_mask_sensitive_fields_and_sanitize() -> None:
    charge = ChargeWebhookPayload(
        external_event_id="evt-001",
        vendor_id="v-1",
        vendor_name="Acme Corp",
        vendor_tax_id="12.345.678/0001-90",
        invoice_number="INV-100",
        cost_center="CC-IT",
        category="CLOUD",
        amount=Decimal("1500.50"),
        currency="BRL",
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 30),
        destination=PaymentDestination(method="PIX", pix_key="financeiro@empresa.com.br"),
    )
    summary = mask_sensitive_fields(charge)
    assert summary["vendor_tax_id"] == "**.345.678/0001-**"
    assert summary["pix_key"] == "fi***@empresa.com.br"
    assert summary["amount"] == "BRL 1500.50"

    raw_values = collect_raw_pii_values(charge)
    cleaned = sanitize_text_for_pii(
        "Pay 12.345.678/0001-90 via financeiro@empresa.com.br", raw_values
    )
    assert "12.345.678/0001-90" not in cleaned
    assert "financeiro@empresa.com.br" not in cleaned
