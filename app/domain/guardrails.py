from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from app.domain.enums import GuardrailOutcome, GuardrailRejectCode, ReviewReasonCode
from app.domain.models import (
    ChargeWebhookPayload,
    GuardrailEvaluation,
    GuardrailFinding,
    PaymentDestination,
    VendorRecord,
)

ALLOWED_CURRENCIES: frozenset[str] = frozenset({"BRL", "USD", "EUR"})
MAX_FUTURE_DUE_DAYS = 90
PAST_DUE_TOLERANCE_DAYS = 0


def _destinations_match(a: PaymentDestination, b: PaymentDestination) -> bool:
    if a.method != b.method:
        return False
    if a.method == "PIX":
        return (a.pix_key or "").strip() == (b.pix_key or "").strip()
    if a.method == "IBAN":
        return (a.iban or "").replace(" ", "").upper() == (b.iban or "").replace(" ", "").upper()
    return (
        (a.bank_code or "").strip() == (b.bank_code or "").strip()
        and (a.branch or "").strip() == (b.branch or "").strip()
        and (a.account_number or "").strip() == (b.account_number or "").strip()
    )


def evaluate_pre_llm_guardrails(
    charge: ChargeWebhookPayload,
    *,
    vendor: VendorRecord | None,
    is_duplicate_invoice: bool,
    auto_approve_limit: Decimal,
    bank_change_cooldown_days: int = 7,
    today: date | None = None,
    now: datetime | None = None,
) -> GuardrailEvaluation:
    """Run deterministic pre-LLM guardrails GR-001 through GR-006.

    Precedence: HARD_REJECT > FORCE_REVIEW > PASS.
    """
    ref_date = today or date.today()
    ref_now = now or datetime.now().astimezone()
    findings: list[GuardrailFinding] = []

    # GR-001: Duplicate invoice
    if is_duplicate_invoice:
        findings.append(
            GuardrailFinding(
                rule_id="GR-001",
                outcome=GuardrailOutcome.HARD_REJECT,
                code=GuardrailRejectCode.DUPLICATE_INVOICE,
                message=(
                    f"Duplicate invoice '{charge.invoice_number}' "
                    f"for vendor '{charge.vendor_id}'"
                ),
            )
        )

    # GR-002: Vendor inactive, blocked, denylisted, or missing
    if vendor is None or vendor.status != "ACTIVE" or vendor.denylisted:
        reason = (
            "missing"
            if vendor is None
            else f"status={vendor.status}, denylisted={vendor.denylisted}"
        )
        findings.append(
            GuardrailFinding(
                rule_id="GR-002",
                outcome=GuardrailOutcome.HARD_REJECT,
                code=GuardrailRejectCode.VENDOR_BLOCKED_OR_INACTIVE,
                message=f"Vendor '{charge.vendor_id}' cannot be paid ({reason})",
            )
        )

    # GR-003: Monetary sanity
    if charge.amount <= Decimal("0") or charge.currency not in ALLOWED_CURRENCIES:
        findings.append(
            GuardrailFinding(
                rule_id="GR-003",
                outcome=GuardrailOutcome.HARD_REJECT,
                code=GuardrailRejectCode.INVALID_AMOUNT_OR_CURRENCY,
                message=f"Invalid amount ({charge.amount}) or currency ({charge.currency})",
            )
        )

    # GR-004: Pix or bank destination change / recent update cooldown
    if vendor is not None:
        destination_changed = not _destinations_match(
            charge.destination, vendor.registered_destination
        )
        updated_at = vendor.bank_updated_at
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=ref_now.tzinfo)
        recently_changed = (ref_now - updated_at) < timedelta(days=bank_change_cooldown_days)
        if destination_changed or recently_changed:
            detail = (
                "payment destination differs from registered bank/Pix data"
                if destination_changed
                else f"vendor bank/Pix data updated within last {bank_change_cooldown_days} days"
            )
            findings.append(
                GuardrailFinding(
                    rule_id="GR-004",
                    outcome=GuardrailOutcome.FORCE_REVIEW,
                    code=ReviewReasonCode.PIX_OR_BANK_CHANGE_DETECTED,
                    message=f"Bank/Pix change alert: {detail}",
                )
            )

    # GR-005: Auto-approve monetary limit
    if charge.amount > auto_approve_limit:
        findings.append(
            GuardrailFinding(
                rule_id="GR-005",
                outcome=GuardrailOutcome.FORCE_REVIEW,
                code=ReviewReasonCode.AMOUNT_ABOVE_AUTO_LIMIT,
                message=(
                    f"Amount {charge.amount:.2f} exceeds "
                    f"auto-approve limit {auto_approve_limit:.2f}"
                ),
            )
        )

    # GR-006: Anomalous due date window
    if charge.due_date < ref_date - timedelta(days=PAST_DUE_TOLERANCE_DAYS):
        findings.append(
            GuardrailFinding(
                rule_id="GR-006",
                outcome=GuardrailOutcome.FORCE_REVIEW,
                code=ReviewReasonCode.RISK_ANOMALY_FLAGGED,
                message=f"Invoice due date {charge.due_date.isoformat()} is past due",
            )
        )
    elif charge.due_date > ref_date + timedelta(days=MAX_FUTURE_DUE_DAYS):
        findings.append(
            GuardrailFinding(
                rule_id="GR-006",
                outcome=GuardrailOutcome.FORCE_REVIEW,
                code=ReviewReasonCode.RISK_ANOMALY_FLAGGED,
                message=(
                    f"Invoice due date {charge.due_date.isoformat()} exceeds "
                    f"{MAX_FUTURE_DUE_DAYS}-day forward window"
                ),
            )
        )

    if any(f.outcome == GuardrailOutcome.HARD_REJECT for f in findings):
        overall = GuardrailOutcome.HARD_REJECT
    elif any(f.outcome == GuardrailOutcome.FORCE_REVIEW for f in findings):
        overall = GuardrailOutcome.FORCE_REVIEW
    else:
        overall = GuardrailOutcome.PASS

    return GuardrailEvaluation(overall_outcome=overall, findings=findings)
