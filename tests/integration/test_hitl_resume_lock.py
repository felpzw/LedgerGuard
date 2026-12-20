from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import cast

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool

from app.adapters.erp_adapter import InMemoryIdempotentErpAdapter
from app.adapters.postgres_repo import PostgresPaymentRepository
from app.domain.enums import PaymentStatus
from app.domain.models import (
    AgentRiskAssessment,
    ChargeWebhookPayload,
    HumanDecision,
    PaymentDestination,
    PolicyCitation,
    VendorRecord,
)
from app.domain.ports import HitlAlertPayload
from app.graph.builder import build_ledgerguard_graph
from app.graph.llm import FakeStructuredLLM
from app.graph.nodes import GraphDependencies
from app.graph.runner import LedgerGuardRunner
from app.graph.serde import build_checkpoint_serde
from app.rag.ingestion import PolicyIngestor
from app.rag.retriever import PgVectorPolicyRetriever
from app.rag.schemas import DeterministicHashEmbeddingProvider, PolicyClauseInput


class _RecordingNotifier:
    def __init__(self) -> None:
        self.alerts: list[HitlAlertPayload] = []

    async def send_review_alert(self, alert: HitlAlertPayload) -> str:
        self.alerts.append(alert)
        return f"msg-{len(self.alerts)}"


async def test_concurrent_hitl_resumes_execute_erp_exactly_once(
    pg_pool: AsyncConnectionPool,
) -> None:
    checkpointer = AsyncPostgresSaver(
        cast(AsyncConnectionPool, pg_pool),
        serde=build_checkpoint_serde(),
    )
    await checkpointer.setup()

    repo = PostgresPaymentRepository(pg_pool)
    embedder = DeterministicHashEmbeddingProvider()
    ingestor = PolicyIngestor(pg_pool, embedder)
    retriever = PgVectorPolicyRetriever(pg_pool, embedder)
    notifier = _RecordingNotifier()
    erp = InMemoryIdempotentErpAdapter()

    policy_text = "category:SAAS cost_center:CC-IT currency:BRL monthly cloud subscription"
    await ingestor.upsert_clause(
        PolicyClauseInput(
            policy_code="POL-FIN-001",
            clause_id="POL-FIN-001#CL-1",
            version="2026.1",
            status="ACTIVE",
            effective_from=date(2026, 1, 1),
            effective_to=date(2026, 12, 31),
            content=policy_text,
        )
    )
    vendor = VendorRecord(
        vendor_id="v-hitl",
        name="HITL Vendor",
        tax_id="12.345.678/0001-90",
        status="ACTIVE",
        registered_destination=PaymentDestination(method="PIX", pix_key="old@vendor.com"),
        bank_updated_at=datetime(2026, 10, 1, tzinfo=UTC),
    )
    await repo.upsert_vendor(vendor)

    charge = ChargeWebhookPayload(
        external_event_id="evt-hitl-001",
        vendor_id="v-hitl",
        vendor_name="HITL Vendor",
        vendor_tax_id="12.345.678/0001-90",
        invoice_number="INV-HITL-1",
        cost_center="CC-IT",
        category="SAAS",
        amount=Decimal("2000.00"),
        currency="BRL",
        issue_date=date.today(),
        due_date=date.today() + timedelta(days=10),
        destination=PaymentDestination(method="PIX", pix_key="new@vendor.com"),
        description="monthly cloud subscription",
    )
    created = await repo.create_payment_run_with_job(
        ingestion_idempotency_key="idem-hitl-lock-1",
        payload_sha256=hashlib.sha256(charge.model_dump_json().encode("utf-8")).hexdigest(),
        charge=charge,
    )

    llm = FakeStructuredLLM(
        response=AgentRiskAssessment(
            recommended_action="AUTO_APPROVE",
            risk_score=10,
            confidence=0.95,
            citations=[
                PolicyCitation(
                    policy_code="POL-FIN-001",
                    clause_id="POL-FIN-001#CL-1",
                    version="2026.1",
                    excerpt="monthly cloud subscription",
                )
            ],
            rationale="LLM tried to approve despite Pix change guardrail.",
        )
    )

    deps = GraphDependencies(
        repo=repo,
        retriever=retriever,
        risk_evaluator=llm,
        notifier=notifier,
        erp=erp,
    )
    graph = build_ledgerguard_graph(deps, checkpointer)
    runner = LedgerGuardRunner(repo=repo, graph=graph)

    # Initial run must pause at pure interrupt() node and send exactly 1 alert
    start_res = await runner.start_charge_flow(created.payment_run.id)
    assert start_res.interrupted is True
    assert start_res.final_status == PaymentStatus.NEEDS_REVIEW
    assert start_res.hitl_action_token is not None
    assert len(notifier.alerts) == 1
    assert erp.execution_count == 0

    token = start_res.hitl_action_token
    decision = HumanDecision(
        action="APPROVE",
        reviewer_id="cfo-1",
        reviewer_channel="TELEGRAM",
        reviewer_name="CFO",
        comment="Confirmed Pix change by phone",
        decided_at=datetime.now(tz=UTC),
    )

    # Two concurrent resumes for the same thread_id / token
    r1, r2 = await asyncio.gather(
        runner.resume_hitl_flow(token=token, decision=decision),
        runner.resume_hitl_flow(token=token, decision=decision),
    )

    assert erp.execution_count == 1
    assert len(notifier.alerts) == 1  # dispatch_hitl_alert never duplicated on resume!
    assert {r1.already_processed, r2.already_processed} == {False, True}
    assert r1.final_status == PaymentStatus.EXECUTED
    assert r2.final_status == PaymentStatus.EXECUTED

    persisted = await repo.get_payment_run(created.payment_run.id)
    assert persisted is not None
    assert persisted.status == PaymentStatus.EXECUTED
    assert persisted.erp_transaction_id is not None
