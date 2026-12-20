from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.enums import GuardrailOutcome, GuardrailRejectCode, ReviewReasonCode


class PaymentDestination(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    method: Literal["PIX", "TED", "IBAN"]
    pix_key: str | None = None
    iban: str | None = None
    bank_code: str | None = None
    branch: str | None = None
    account_number: str | None = None


class ChargeWebhookPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    external_event_id: str = Field(min_length=4, max_length=128)
    vendor_id: str = Field(min_length=2, max_length=64)
    vendor_name: str = Field(min_length=2, max_length=200)
    vendor_tax_id: str = Field(description="CPF ou CNPJ sem formatação ou formatado")
    invoice_number: str = Field(min_length=1, max_length=64)
    cost_center: str = Field(min_length=2, max_length=64)
    category: str = Field(min_length=2, max_length=64)
    amount: Decimal = Field(gt=Decimal("0"))
    currency: Literal["BRL", "USD", "EUR"] = "BRL"
    issue_date: date
    due_date: date
    destination: PaymentDestination
    description: str = Field(default="", max_length=500)

    @field_validator("amount")
    @classmethod
    def validate_two_decimal_places(cls, v: Decimal) -> Decimal:
        exponent = v.as_tuple().exponent
        if isinstance(exponent, int) and exponent < -2:
            raise ValueError("amount must have at most 2 decimal places")
        return v

    @property
    def amount_cents(self) -> int:
        return int((self.amount * Decimal("100")).to_integral_exact())


class VendorBankSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    method: Literal["PIX", "TED", "IBAN"]
    pix_key: str | None = None
    iban: str | None = None
    bank_code: str | None = None
    branch: str | None = None
    account_number: str | None = None
    changed_at: datetime


class VendorRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    vendor_id: str
    name: str
    tax_id: str
    status: Literal["ACTIVE", "BLOCKED", "INACTIVE"]
    denylisted: bool = False
    registered_destination: PaymentDestination
    bank_updated_at: datetime


class GuardrailFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    rule_id: str
    outcome: GuardrailOutcome
    code: GuardrailRejectCode | ReviewReasonCode
    message: str


class GuardrailEvaluation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    overall_outcome: GuardrailOutcome
    findings: list[GuardrailFinding] = Field(default_factory=list)


class PolicyCitation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_code: str
    clause_id: str
    version: str
    excerpt: str = Field(min_length=10, max_length=400)


class AgentRiskAssessment(BaseModel):
    """Strict structured output contract for the LLM."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    recommended_action: Literal["AUTO_APPROVE", "NEEDS_REVIEW"]
    risk_score: int = Field(ge=0, le=100)
    confidence: float = Field(ge=0.0, le=1.0)
    citations: list[PolicyCitation] = Field(default_factory=list)
    anomaly_flags: list[str] = Field(default_factory=list)
    rationale: str = Field(min_length=20, max_length=1000)


class HumanDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Literal["APPROVE", "REJECT"]
    reviewer_id: str
    reviewer_channel: Literal["TELEGRAM", "SLACK"]
    reviewer_name: str
    comment: str | None = None
    decided_at: datetime


class AuditEventRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    payment_run_id: UUID
    thread_id: str
    event_type: str
    actor_type: Literal["SYSTEM", "GUARDRAIL", "AGENT", "HUMAN", "ERP"]
    actor_id: str
    decision_snapshot: dict[str, object]
