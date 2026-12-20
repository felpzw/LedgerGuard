from __future__ import annotations

from decimal import Decimal

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from app.domain.enums import (
    GuardrailOutcome,
    GuardrailRejectCode,
    PaymentStatus,
    ReviewReasonCode,
)
from app.domain.models import (
    AgentRiskAssessment,
    AuditEventRecord,
    ChargeWebhookPayload,
    GuardrailEvaluation,
    GuardrailFinding,
    HumanDecision,
    PaymentDestination,
    PolicyCitation,
    VendorBankSnapshot,
    VendorRecord,
)
from app.domain.ports import PolicyChunkDTO
from app.rag.schemas import PolicyChunk

LEDGERGUARD_MSGPACK_ALLOWLIST: tuple[tuple[str, str], ...] = (
    (ChargeWebhookPayload.__module__, ChargeWebhookPayload.__name__),
    (PaymentDestination.__module__, PaymentDestination.__name__),
    (VendorRecord.__module__, VendorRecord.__name__),
    (VendorBankSnapshot.__module__, VendorBankSnapshot.__name__),
    (GuardrailEvaluation.__module__, GuardrailEvaluation.__name__),
    (GuardrailFinding.__module__, GuardrailFinding.__name__),
    (AgentRiskAssessment.__module__, AgentRiskAssessment.__name__),
    (PolicyCitation.__module__, PolicyCitation.__name__),
    (HumanDecision.__module__, HumanDecision.__name__),
    (AuditEventRecord.__module__, AuditEventRecord.__name__),
    (PolicyChunk.__module__, PolicyChunk.__name__),
    (PolicyChunkDTO.__module__, PolicyChunkDTO.__name__),
    (PaymentStatus.__module__, PaymentStatus.__name__),
    (GuardrailOutcome.__module__, GuardrailOutcome.__name__),
    (ReviewReasonCode.__module__, ReviewReasonCode.__name__),
    (GuardrailRejectCode.__module__, GuardrailRejectCode.__name__),
    (Decimal.__module__, Decimal.__name__),
)


def build_checkpoint_serde() -> JsonPlusSerializer:
    """Return a JsonPlusSerializer with an explicit allowlist of LedgerGuard domain types."""
    return JsonPlusSerializer(allowed_msgpack_modules=LEDGERGUARD_MSGPACK_ALLOWLIST)
