from __future__ import annotations

from typing import Literal, TypedDict

from app.domain.enums import PaymentStatus, ReviewReasonCode
from app.domain.models import (
    AgentRiskAssessment,
    ChargeWebhookPayload,
    GuardrailEvaluation,
    HumanDecision,
)
from app.rag.schemas import PolicyChunk


class LedgerGuardState(TypedDict, total=False):
    # Identity and correlation
    payment_run_id: str
    thread_id: str
    execution_idempotency_key: str

    # Normalized input
    charge: ChargeWebhookPayload
    masked_summary: dict[str, str]

    # Pre-LLM deterministic guardrail results
    guardrail_eval: GuardrailEvaluation
    force_review: bool

    # RAG context
    retrieved_policies: list[PolicyChunk]
    rag_error: str | None

    # LLM evaluation
    risk_assessment: AgentRiskAssessment | None
    llm_error: str | None

    # Post-LLM deterministic gate decision
    fail_closed_reasons: list[ReviewReasonCode]
    routing_decision: Literal["REJECT", "AUTO_APPROVE", "NEEDS_REVIEW"]

    # HITL (side-effect dispatch separated from pure interrupt)
    hitl_action_token: str | None
    hitl_dispatched: bool
    human_decision: HumanDecision | None

    # Execution and terminal state
    erp_transaction_id: str | None
    final_status: PaymentStatus
