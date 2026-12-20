from __future__ import annotations

import ast
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.adapters.erp_adapter import InMemoryIdempotentErpAdapter
from app.domain.enums import PaymentStatus, ReviewReasonCode
from app.domain.models import (
    AgentRiskAssessment,
    AuditEventRecord,
    ChargeWebhookPayload,
    PaymentDestination,
    PolicyCitation,
    VendorRecord,
)
from app.domain.ports import HitlAlertPayload, PolicyChunkDTO
from app.graph.llm import FakeStructuredLLM
from app.graph.nodes import GraphDependencies, make_nodes
from app.graph.state import LedgerGuardState
from app.rag.schemas import PolicyChunk


class _StubRepo:
    def __init__(self) -> None:
        self.events: list[AuditEventRecord] = []

    async def append_audit_event(self, event: AuditEventRecord) -> int:
        self.events.append(event)
        return len(self.events)

    async def has_active_duplicate_invoice(
        self, vendor_id: str, invoice_number: str, *, exclude_payment_run_id: Any = None
    ) -> bool:
        return False

    async def get_vendor(self, vendor_id: str) -> VendorRecord | None:
        return None


class _StubRetriever:
    async def retrieve_active(self, **kwargs: Any) -> list[PolicyChunkDTO]:
        return []


class _StubNotifier:
    async def send_review_alert(self, alert: HitlAlertPayload) -> str:
        return alert.action_token


def _sample_policy() -> PolicyChunk:
    return PolicyChunk(
        policy_code="POL-FIN-001",
        clause_id="POL-FIN-001#CL-4.2",
        version="2026.1",
        status="ACTIVE",
        effective_from=date(2026, 1, 1),
        effective_to=date(2026, 12, 31),
        content="Auto-approval permitted for verified SaaS invoices up to BRL 5000.",
        similarity=0.95,
    )


def _sample_charge() -> ChargeWebhookPayload:
    return ChargeWebhookPayload(
        external_event_id="evt-gate-1",
        vendor_id="v-1",
        vendor_name="Acme",
        vendor_tax_id="12.345.678/0001-90",
        invoice_number="INV-1",
        cost_center="CC-IT",
        category="SAAS",
        amount=Decimal("500.00"),
        currency="BRL",
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 30),
        destination=PaymentDestination(method="PIX", pix_key="billing@acme.com"),
    )


def _make_gate() -> tuple[Any, _StubRepo]:
    repo = _StubRepo()
    deps = GraphDependencies(
        repo=repo,  # type: ignore[arg-type]
        retriever=_StubRetriever(),
        risk_evaluator=FakeStructuredLLM(),
        notifier=_StubNotifier(),
        erp=InMemoryIdempotentErpAdapter(),
    )
    nodes = make_nodes(deps)
    return nodes["verify_citations_and_gate"], repo


async def test_valid_citation_passes_all_six_gates() -> None:
    gate, repo = _make_gate()
    policy = _sample_policy()
    state: LedgerGuardState = {
        "payment_run_id": str(uuid4()),
        "thread_id": "t-1",
        "charge": _sample_charge(),
        "force_review": False,
        "llm_error": None,
        "retrieved_policies": [policy],
        "fail_closed_reasons": [],
        "risk_assessment": AgentRiskAssessment(
            recommended_action="AUTO_APPROVE",
            risk_score=10,
            confidence=0.95,
            citations=[
                PolicyCitation(
                    policy_code=policy.policy_code,
                    clause_id=policy.clause_id,
                    version=policy.version,
                    excerpt="Auto-approval permitted for verified SaaS invoices.",
                )
            ],
            rationale="Verified SaaS vendor invoice under policy limit with valid citation.",
        ),
    }
    out = await gate(state)
    assert out["routing_decision"] == "AUTO_APPROVE"
    assert out["final_status"] == PaymentStatus.AUTO_APPROVED
    assert repo.events == []


async def test_hallucinated_citation_fails_closed_to_needs_review() -> None:
    gate, repo = _make_gate()
    policy = _sample_policy()
    state: LedgerGuardState = {
        "payment_run_id": str(uuid4()),
        "thread_id": "t-2",
        "charge": _sample_charge(),
        "force_review": False,
        "llm_error": None,
        "retrieved_policies": [policy],
        "fail_closed_reasons": [],
        "risk_assessment": AgentRiskAssessment(
            recommended_action="AUTO_APPROVE",
            risk_score=5,
            confidence=0.99,
            citations=[
                PolicyCitation(
                    policy_code="POL-FAKE-999",
                    clause_id="POL-FAKE-999#GHOST",
                    version="2099.9",
                    excerpt="Invented clause that does not exist in context.",
                )
            ],
            rationale="Attempting auto-approval with fabricated policy citation.",
        ),
    }
    out = await gate(state)
    assert out["routing_decision"] == "NEEDS_REVIEW"
    assert ReviewReasonCode.MISSING_OR_INVALID_CITATION in out["fail_closed_reasons"]
    assert len(repo.events) == 1


async def test_empty_citations_fails_closed_to_needs_review() -> None:
    gate, _ = _make_gate()
    policy = _sample_policy()
    state: LedgerGuardState = {
        "payment_run_id": str(uuid4()),
        "thread_id": "t-3",
        "charge": _sample_charge(),
        "force_review": False,
        "llm_error": None,
        "retrieved_policies": [policy],
        "fail_closed_reasons": [],
        "risk_assessment": AgentRiskAssessment(
            recommended_action="AUTO_APPROVE",
            risk_score=5,
            confidence=0.99,
            citations=[],
            rationale="Attempting auto-approval without any policy citation attached.",
        ),
    }
    out = await gate(state)
    assert out["routing_decision"] == "NEEDS_REVIEW"
    assert ReviewReasonCode.MISSING_OR_INVALID_CITATION in out["fail_closed_reasons"]


async def test_force_review_cannot_be_overridden_by_llm() -> None:
    gate, _ = _make_gate()
    policy = _sample_policy()
    state: LedgerGuardState = {
        "payment_run_id": str(uuid4()),
        "thread_id": "t-4",
        "charge": _sample_charge(),
        "force_review": True,
        "llm_error": None,
        "retrieved_policies": [policy],
        "fail_closed_reasons": [ReviewReasonCode.PIX_OR_BANK_CHANGE_DETECTED],
        "risk_assessment": AgentRiskAssessment(
            recommended_action="AUTO_APPROVE",
            risk_score=1,
            confidence=1.0,
            citations=[
                PolicyCitation(
                    policy_code=policy.policy_code,
                    clause_id=policy.clause_id,
                    version=policy.version,
                    excerpt="Auto-approval permitted for verified SaaS invoices.",
                )
            ],
            rationale="LLM strongly recommends auto approval despite Pix change.",
        ),
    }
    out = await gate(state)
    assert out["routing_decision"] == "NEEDS_REVIEW"
    assert ReviewReasonCode.PIX_OR_BANK_CHANGE_DETECTED in out["fail_closed_reasons"]


def test_await_human_decision_node_is_strictly_pure() -> None:
    nodes_path = Path(__file__).resolve().parents[2] / "app" / "graph" / "nodes.py"
    tree = ast.parse(nodes_path.read_text(encoding="utf-8"))
    target_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "await_human_decision"
    )
    assert not isinstance(target_fn, ast.AsyncFunctionDef)
    forbidden_names = {"deps", "httpx", "requests", "logger", "print", "uuid4", "datetime", "open"}
    for node in ast.walk(target_fn):
        if isinstance(node, ast.Name):
            assert node.id not in forbidden_names, f"Impure symbol '{node.id}' in HITL node"
        if isinstance(node, ast.Attribute):
            assert node.attr not in {"post", "execute", "send_review_alert", "info", "error"}
            if node.attr == "get":
                assert isinstance(node.value, ast.Name) and node.value.id == "state"
