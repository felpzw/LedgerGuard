from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from langgraph.types import interrupt
from pydantic import ValidationError

from app.domain.enums import GuardrailOutcome, PaymentStatus, ReviewReasonCode
from app.domain.guardrails import evaluate_pre_llm_guardrails
from app.domain.masking import mask_sensitive_fields
from app.domain.models import AuditEventRecord, HumanDecision
from app.domain.ports import (
    ErpPaymentPort,
    HitlAlertPayload,
    HitlNotifierPort,
    PaymentRepositoryPort,
    PolicyRetrieverPort,
    RiskEvaluatorPort,
)
from app.graph.state import LedgerGuardState
from app.rag.schemas import PolicyChunk


@dataclass(frozen=True)
class GraphDependencies:
    repo: PaymentRepositoryPort
    retriever: PolicyRetrieverPort
    risk_evaluator: RiskEvaluatorPort
    notifier: HitlNotifierPort
    erp: ErpPaymentPort
    auto_approve_limit: Decimal = Decimal("5000.00")
    bank_change_cooldown_days: int = 7
    max_auto_approve_risk_score: int = 25
    min_auto_approve_confidence: float = 0.85
    rag_min_similarity: float = 0.65
    rag_top_k: int = 5
    llm_timeout_seconds: float = 15.0
    hitl_token_ttl_seconds: int = 86400


def await_human_decision(state: LedgerGuardState) -> dict[str, object]:
    """Strictly PURE HITL interrupt node — ZERO network, DB, logging, or non-deterministic I/O."""
    resume_payload = interrupt(
        {
            "payment_run_id": state["payment_run_id"],
            "thread_id": state["thread_id"],
            "reasons": [r.value for r in state.get("fail_closed_reasons", [])],
        }
    )
    decision = HumanDecision.model_validate(resume_payload)
    next_status = (
        PaymentStatus.APPROVED_BY_HUMAN
        if decision.action == "APPROVE"
        else PaymentStatus.REJECTED_BY_HUMAN
    )
    return {
        "human_decision": decision,
        "final_status": next_status,
    }


def make_nodes(deps: GraphDependencies) -> dict[str, object]:
    async def run_deterministic_guardrails(state: LedgerGuardState) -> dict[str, object]:
        charge = state["charge"]
        run_id = UUID(state["payment_run_id"])
        masked_summary = mask_sensitive_fields(charge)

        is_dup = await deps.repo.has_active_duplicate_invoice(
            charge.vendor_id,
            charge.invoice_number,
            exclude_payment_run_id=run_id,
        )
        vendor = await deps.repo.get_vendor(charge.vendor_id)
        evaluation = evaluate_pre_llm_guardrails(
            charge,
            vendor=vendor,
            is_duplicate_invoice=is_dup,
            auto_approve_limit=deps.auto_approve_limit,
            bank_change_cooldown_days=deps.bank_change_cooldown_days,
            today=date.today(),
        )

        reasons: list[ReviewReasonCode] = list(state.get("fail_closed_reasons", []))
        if evaluation.overall_outcome == GuardrailOutcome.HARD_REJECT:
            return {
                "masked_summary": masked_summary,
                "guardrail_eval": evaluation,
                "force_review": False,
                "fail_closed_reasons": reasons,
                "routing_decision": "REJECT",
                "final_status": PaymentStatus.REJECTED_BY_GUARDRAIL,
            }

        force_review = evaluation.overall_outcome == GuardrailOutcome.FORCE_REVIEW
        if force_review:
            for finding in evaluation.findings:
                if isinstance(finding.code, ReviewReasonCode) and finding.code not in reasons:
                    reasons.append(finding.code)

        return {
            "masked_summary": masked_summary,
            "guardrail_eval": evaluation,
            "force_review": force_review,
            "fail_closed_reasons": reasons,
        }

    async def retrieve_active_policies(state: LedgerGuardState) -> dict[str, object]:
        charge = state["charge"]
        reasons: list[ReviewReasonCode] = list(state.get("fail_closed_reasons", []))
        query_text = (
            f"category:{charge.category} cost_center:{charge.cost_center} "
            f"currency:{charge.currency} {charge.description}"
        ).strip()
        try:
            raw_chunks = await deps.retriever.retrieve_active(
                query_text=query_text,
                ref_date=charge.issue_date,
                category=charge.category,
                cost_center=charge.cost_center,
                top_k=deps.rag_top_k,
                min_similarity=deps.rag_min_similarity,
            )
        except Exception as exc:
            if ReviewReasonCode.RAG_RETRIEVAL_ERROR not in reasons:
                reasons.append(ReviewReasonCode.RAG_RETRIEVAL_ERROR)
            return {
                "retrieved_policies": [],
                "rag_error": str(exc),
                "fail_closed_reasons": reasons,
                "routing_decision": "NEEDS_REVIEW",
            }

        chunks = [PolicyChunk.model_validate(c.model_dump()) for c in raw_chunks]
        if not chunks:
            if ReviewReasonCode.POLICY_NOT_FOUND_OR_EXPIRED not in reasons:
                reasons.append(ReviewReasonCode.POLICY_NOT_FOUND_OR_EXPIRED)
            return {
                "retrieved_policies": [],
                "rag_error": None,
                "fail_closed_reasons": reasons,
                "routing_decision": "NEEDS_REVIEW",
            }

        return {
            "retrieved_policies": chunks,
            "rag_error": None,
        }

    async def evaluate_policy_and_risk(state: LedgerGuardState) -> dict[str, object]:
        masked_summary = state["masked_summary"]
        policies = state.get("retrieved_policies", [])
        try:
            assessment = await asyncio.wait_for(
                deps.risk_evaluator.evaluate(
                    masked_summary=masked_summary,
                    policies=policies,
                ),
                timeout=deps.llm_timeout_seconds,
            )
        except (TimeoutError, ValidationError, Exception) as exc:
            return {
                "risk_assessment": None,
                "llm_error": f"{type(exc).__name__}: {exc}",
            }

        return {
            "risk_assessment": assessment,
            "llm_error": None,
        }

    async def verify_citations_and_gate(state: LedgerGuardState) -> dict[str, object]:
        reasons: list[ReviewReasonCode] = list(state.get("fail_closed_reasons", []))
        force_review = bool(state.get("force_review", False))
        llm_error = state.get("llm_error")
        assessment = state.get("risk_assessment")
        policies = state.get("retrieved_policies", [])

        # Gate 1: No pre-LLM force review
        passed = not force_review

        # Gate 2: No LLM error and non-null structured assessment
        if llm_error is not None or assessment is None:
            if ReviewReasonCode.LLM_TIMEOUT_OR_SCHEMA_ERROR not in reasons:
                reasons.append(ReviewReasonCode.LLM_TIMEOUT_OR_SCHEMA_ERROR)
            passed = False
        else:
            # Gate 3: LLM recommends AUTO_APPROVE
            if assessment.recommended_action != "AUTO_APPROVE":
                if ReviewReasonCode.RISK_ANOMALY_FLAGGED not in reasons:
                    reasons.append(ReviewReasonCode.RISK_ANOMALY_FLAGGED)
                passed = False

            # Gate 4: Risk score <= threshold
            if assessment.risk_score > deps.max_auto_approve_risk_score:
                if ReviewReasonCode.RISK_ANOMALY_FLAGGED not in reasons:
                    reasons.append(ReviewReasonCode.RISK_ANOMALY_FLAGGED)
                passed = False

            # Gate 5: Confidence >= threshold
            if assessment.confidence < deps.min_auto_approve_confidence:
                if ReviewReasonCode.LOW_CONFIDENCE_DECISION not in reasons:
                    reasons.append(ReviewReasonCode.LOW_CONFIDENCE_DECISION)
                passed = False

            # Gate 6: Strict literal citation verification against retrieved_policies
            valid_tuples = {
                (p.policy_code, p.clause_id, p.version) for p in policies
            }
            citations = assessment.citations
            citations_valid = len(citations) >= 1 and all(
                (c.policy_code, c.clause_id, c.version) in valid_tuples for c in citations
            )
            if not citations_valid:
                if ReviewReasonCode.MISSING_OR_INVALID_CITATION not in reasons:
                    reasons.append(ReviewReasonCode.MISSING_OR_INVALID_CITATION)
                passed = False

        if passed:
            return {
                "fail_closed_reasons": reasons,
                "routing_decision": "AUTO_APPROVE",
                "final_status": PaymentStatus.AUTO_APPROVED,
            }

        await deps.repo.append_audit_event(
            AuditEventRecord(
                payment_run_id=UUID(state["payment_run_id"]),
                thread_id=state["thread_id"],
                event_type="GATE_FAIL_CLOSED_NEEDS_REVIEW",
                actor_type="GUARDRAIL",
                actor_id="verify_citations_and_gate",
                decision_snapshot={
                    "reasons": [r.value for r in reasons],
                    "force_review": force_review,
                    "llm_error": llm_error,
                    "risk_score": assessment.risk_score if assessment else None,
                    "confidence": assessment.confidence if assessment else None,
                },
            )
        )
        return {
            "fail_closed_reasons": reasons,
            "routing_decision": "NEEDS_REVIEW",
            "final_status": PaymentStatus.NEEDS_REVIEW,
        }

    async def dispatch_hitl_alert(state: LedgerGuardState) -> dict[str, object]:
        # Strictly idempotent side-effect node separated from interrupt()
        if state.get("hitl_dispatched"):
            return {}

        run_id = UUID(state["payment_run_id"])
        thread_id = state["thread_id"]
        reasons = list(state.get("fail_closed_reasons", []))
        primary_reason = reasons[0].value if reasons else None

        token = await deps.repo.create_hitl_token(
            payment_run_id=run_id,
            thread_id=thread_id,
            ttl_seconds=deps.hitl_token_ttl_seconds,
        )
        await deps.repo.update_payment_status(
            run_id,
            PaymentStatus.NEEDS_REVIEW,
            fail_closed_reason=primary_reason,
        )

        assessment = state.get("risk_assessment")
        cited_clause_ids = [c.clause_id for c in assessment.citations] if assessment else []
        alert = HitlAlertPayload(
            payment_run_id=state["payment_run_id"],
            thread_id=thread_id,
            action_token=token,
            masked_summary=state["masked_summary"],
            reasons=reasons,
            risk_score=assessment.risk_score if assessment else None,
            cited_clause_ids=cited_clause_ids,
            rationale=(
                assessment.rationale
                if assessment
                else state.get("rag_error") or state.get("llm_error")
            ),
        )
        await deps.notifier.send_review_alert(alert)

        return {
            "hitl_dispatched": True,
            "hitl_action_token": token,
            "final_status": PaymentStatus.NEEDS_REVIEW,
        }

    async def execute_payment(state: LedgerGuardState) -> dict[str, object]:
        receipt = await deps.erp.execute_payment(
            idempotency_key=state["execution_idempotency_key"],
            charge=state["charge"],
        )
        if receipt.status == "EXECUTED":
            return {
                "erp_transaction_id": receipt.erp_transaction_id,
                "final_status": PaymentStatus.EXECUTED,
            }
        return {
            "erp_transaction_id": receipt.erp_transaction_id,
            "final_status": PaymentStatus.EXECUTION_FAILED,
        }

    async def finalize_audit(state: LedgerGuardState) -> dict[str, object]:
        run_id = UUID(state["payment_run_id"])
        final_status = state["final_status"]
        reasons = [r.value for r in state.get("fail_closed_reasons", [])]
        primary_reason = reasons[0] if reasons else None
        erp_tx_id = state.get("erp_transaction_id")

        await deps.repo.update_payment_status(
            run_id,
            final_status,
            fail_closed_reason=primary_reason,
            erp_transaction_id=erp_tx_id,
        )

        assessment = state.get("risk_assessment")
        human_decision = state.get("human_decision")
        guardrail_eval = state.get("guardrail_eval")
        policies = state.get("retrieved_policies", [])

        await deps.repo.append_audit_event(
            AuditEventRecord(
                payment_run_id=run_id,
                thread_id=state["thread_id"],
                event_type=f"PAYMENT_FINALIZED_{final_status.value}",
                actor_type="SYSTEM",
                actor_id="finalize_audit",
                decision_snapshot={
                    "final_status": final_status.value,
                    "routing_decision": state.get("routing_decision"),
                    "fail_closed_reasons": reasons,
                    "guardrail_outcome": (
                        guardrail_eval.overall_outcome.value if guardrail_eval else None
                    ),
                    "guardrail_findings": (
                        [f.model_dump(mode="json") for f in guardrail_eval.findings]
                        if guardrail_eval
                        else []
                    ),
                    "retrieved_clauses": [
                        {
                            "policy_code": p.policy_code,
                            "clause_id": p.clause_id,
                            "version": p.version,
                        }
                        for p in policies
                    ],
                    "citations": (
                        [c.model_dump(mode="json") for c in assessment.citations]
                        if assessment
                        else []
                    ),
                    "risk_score": assessment.risk_score if assessment else None,
                    "human_decision": (
                        human_decision.model_dump(mode="json") if human_decision else None
                    ),
                    "erp_transaction_id": erp_tx_id,
                },
            )
        )
        return {"final_status": final_status}

    return {
        "run_deterministic_guardrails": run_deterministic_guardrails,
        "retrieve_active_policies": retrieve_active_policies,
        "evaluate_policy_and_risk": evaluate_policy_and_risk,
        "verify_citations_and_gate": verify_citations_and_gate,
        "dispatch_hitl_alert": dispatch_hitl_alert,
        "await_human_decision": await_human_decision,
        "execute_payment": execute_payment,
        "finalize_audit": finalize_audit,
    }
