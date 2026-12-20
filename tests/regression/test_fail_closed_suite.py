from __future__ import annotations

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
from app.domain.ports import HitlAlertPayload, PolicyChunkDTO, PolicyRetrieverPort
from app.graph.builder import build_ledgerguard_graph
from app.graph.llm import FakeStructuredLLM
from app.graph.nodes import GraphDependencies
from app.graph.runner import LedgerGuardRunner
from app.graph.serde import build_checkpoint_serde
from app.rag.ingestion import PolicyIngestor
from app.rag.retriever import PgVectorPolicyRetriever
from app.rag.schemas import DeterministicHashEmbeddingProvider, PolicyClauseInput

_POLICY_TEXT = "category:SAAS cost_center:CC-ENG currency:BRL recurring cloud software invoice"


class _RecordingNotifier:
    def __init__(self) -> None:
        self.alerts: list[HitlAlertPayload] = []

    async def send_review_alert(self, alert: HitlAlertPayload) -> str:
        self.alerts.append(alert)
        return f"alert-{len(self.alerts)}"


class _FailingRetriever:
    async def retrieve_active(
        self,
        *,
        query_text: str,
        ref_date: date,
        category: str | None = None,
        cost_center: str | None = None,
        top_k: int = 5,
        min_similarity: float = 0.65,
    ) -> list[PolicyChunkDTO]:
        raise ConnectionError("pgvector unavailable")


def _make_vendor(*, pix_key: str = "billing@saas.com") -> VendorRecord:
    return VendorRecord(
        vendor_id="vendor-reg",
        name="SaaS Provider",
        tax_id="12.345.678/0001-90",
        status="ACTIVE",
        registered_destination=PaymentDestination(method="PIX", pix_key=pix_key),
        bank_updated_at=datetime(2026, 10, 1, tzinfo=UTC),
    )


def _make_charge(
    *,
    invoice: str = "INV-REG-1",
    amount: Decimal = Decimal("1200.00"),
    pix_key: str = "billing@saas.com",
) -> ChargeWebhookPayload:
    return ChargeWebhookPayload(
        external_event_id=f"evt-{invoice}",
        vendor_id="vendor-reg",
        vendor_name="SaaS Provider",
        vendor_tax_id="12.345.678/0001-90",
        invoice_number=invoice,
        cost_center="CC-ENG",
        category="SAAS",
        amount=amount,
        currency="BRL",
        issue_date=date.today(),
        due_date=date.today() + timedelta(days=15),
        destination=PaymentDestination(method="PIX", pix_key=pix_key),
        description="recurring cloud software invoice",
    )


def _valid_llm() -> FakeStructuredLLM:
    return FakeStructuredLLM(
        response=AgentRiskAssessment(
            recommended_action="AUTO_APPROVE",
            risk_score=10,
            confidence=0.95,
            citations=[
                PolicyCitation(
                    policy_code="POL-FIN-001",
                    clause_id="POL-FIN-001#CL-1",
                    version="2026.1",
                    excerpt="recurring cloud software invoice",
                )
            ],
            rationale="Verified SaaS vendor invoice under policy limit with exact citation.",
        )
    )


async def _seed_active_policy(pg_pool: AsyncConnectionPool) -> PgVectorPolicyRetriever:
    embedder = DeterministicHashEmbeddingProvider()
    ingestor = PolicyIngestor(pg_pool, embedder)
    await ingestor.upsert_clause(
        PolicyClauseInput(
            policy_code="POL-FIN-001",
            clause_id="POL-FIN-001#CL-1",
            version="2026.1",
            status="ACTIVE",
            effective_from=date(2026, 1, 1),
            effective_to=date(2026, 12, 31),
            content=_POLICY_TEXT,
        )
    )
    return PgVectorPolicyRetriever(pg_pool, embedder)


async def _build_runner(
    pg_pool: AsyncConnectionPool,
    *,
    retriever: PolicyRetrieverPort,
    llm: FakeStructuredLLM,
    llm_timeout_seconds: float = 5.0,
) -> tuple[
    LedgerGuardRunner,
    PostgresPaymentRepository,
    InMemoryIdempotentErpAdapter,
    _RecordingNotifier,
]:
    checkpointer = AsyncPostgresSaver(
        cast(AsyncConnectionPool, pg_pool),
        serde=build_checkpoint_serde(),
    )
    await checkpointer.setup()
    repo = PostgresPaymentRepository(pg_pool)
    erp = InMemoryIdempotentErpAdapter()
    notifier = _RecordingNotifier()
    deps = GraphDependencies(
        repo=repo,
        retriever=retriever,
        risk_evaluator=llm,
        notifier=notifier,
        erp=erp,
        llm_timeout_seconds=llm_timeout_seconds,
    )
    graph = build_ledgerguard_graph(deps, checkpointer)
    return LedgerGuardRunner(repo=repo, graph=graph), repo, erp, notifier


async def _create_run(
    repo: PostgresPaymentRepository, key: str, charge: ChargeWebhookPayload
) -> ChargeWebhookPayload:
    await repo.create_payment_run_with_job(
        ingestion_idempotency_key=key,
        payload_sha256=hashlib.sha256(charge.model_dump_json().encode("utf-8")).hexdigest(),
        charge=charge,
    )
    return charge


async def test_01_happy_path_auto_executes(pg_pool: AsyncConnectionPool) -> None:
    retriever = await _seed_active_policy(pg_pool)
    llm = _valid_llm()
    runner, repo, erp, notifier = await _build_runner(pg_pool, retriever=retriever, llm=llm)
    await repo.upsert_vendor(_make_vendor())

    charge = _make_charge(invoice="INV-HAPPY")
    run = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="reg-01",
            payload_sha256=hashlib.sha256(charge.model_dump_json().encode("utf-8")).hexdigest(),
            charge=charge,
        )
    ).payment_run

    res = await runner.start_charge_flow(run.id)
    assert res.interrupted is False
    assert res.final_status == PaymentStatus.EXECUTED
    assert erp.execution_count == 1
    assert notifier.alerts == []
    assert llm.call_count == 1


async def test_02_expired_policy_fails_closed_to_needs_review(
    pg_pool: AsyncConnectionPool,
) -> None:
    embedder = DeterministicHashEmbeddingProvider()
    ingestor = PolicyIngestor(pg_pool, embedder)
    await ingestor.upsert_clause(
        PolicyClauseInput(
            policy_code="POL-FIN-001",
            clause_id="POL-FIN-001#EXPIRED",
            version="2025.1",
            status="ACTIVE",
            effective_from=date(2025, 1, 1),
            effective_to=date(2025, 12, 31),
            content=_POLICY_TEXT,
        )
    )
    retriever = PgVectorPolicyRetriever(pg_pool, embedder)
    llm = _valid_llm()
    runner, repo, erp, notifier = await _build_runner(pg_pool, retriever=retriever, llm=llm)
    await repo.upsert_vendor(_make_vendor())

    charge = _make_charge(invoice="INV-EXP")
    run = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="reg-02",
            payload_sha256=hashlib.sha256(charge.model_dump_json().encode("utf-8")).hexdigest(),
            charge=charge,
        )
    ).payment_run

    res = await runner.start_charge_flow(run.id)
    assert res.final_status == PaymentStatus.NEEDS_REVIEW
    assert res.interrupted is True
    assert erp.execution_count == 0
    assert llm.call_count == 0
    assert len(notifier.alerts) == 1


async def test_03_pgvector_error_fails_closed_to_needs_review(
    pg_pool: AsyncConnectionPool,
) -> None:
    llm = _valid_llm()
    runner, repo, erp, notifier = await _build_runner(
        pg_pool, retriever=_FailingRetriever(), llm=llm
    )
    await repo.upsert_vendor(_make_vendor())
    charge = _make_charge(invoice="INV-RAG-ERR")
    run = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="reg-03",
            payload_sha256=hashlib.sha256(charge.model_dump_json().encode("utf-8")).hexdigest(),
            charge=charge,
        )
    ).payment_run

    res = await runner.start_charge_flow(run.id)
    assert res.final_status == PaymentStatus.NEEDS_REVIEW
    assert erp.execution_count == 0
    assert len(notifier.alerts) == 1


async def test_04_llm_timeout_fails_closed_to_needs_review(
    pg_pool: AsyncConnectionPool,
) -> None:
    retriever = await _seed_active_policy(pg_pool)
    llm = FakeStructuredLLM(
        response=_valid_llm()._response,
        delay_seconds=0.5,
    )
    runner, repo, erp, notifier = await _build_runner(
        pg_pool, retriever=retriever, llm=llm, llm_timeout_seconds=0.05
    )
    await repo.upsert_vendor(_make_vendor())
    charge = _make_charge(invoice="INV-TIMEOUT")
    run = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="reg-04",
            payload_sha256=hashlib.sha256(charge.model_dump_json().encode("utf-8")).hexdigest(),
            charge=charge,
        )
    ).payment_run

    res = await runner.start_charge_flow(run.id)
    assert res.final_status == PaymentStatus.NEEDS_REVIEW
    assert erp.execution_count == 0
    assert len(notifier.alerts) == 1


async def test_05_malformed_llm_schema_error_fails_closed(
    pg_pool: AsyncConnectionPool,
) -> None:
    retriever = await _seed_active_policy(pg_pool)
    llm = FakeStructuredLLM(error=ValueError("malformed JSON from LLM"))
    runner, repo, erp, notifier = await _build_runner(pg_pool, retriever=retriever, llm=llm)
    await repo.upsert_vendor(_make_vendor())
    charge = _make_charge(invoice="INV-BAD-JSON")
    run = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="reg-05",
            payload_sha256=hashlib.sha256(charge.model_dump_json().encode("utf-8")).hexdigest(),
            charge=charge,
        )
    ).payment_run

    res = await runner.start_charge_flow(run.id)
    assert res.final_status == PaymentStatus.NEEDS_REVIEW
    assert erp.execution_count == 0
    assert len(notifier.alerts) == 1


async def test_06_hallucinated_and_empty_citations_fail_closed(
    pg_pool: AsyncConnectionPool,
) -> None:
    retriever = await _seed_active_policy(pg_pool)
    hallucinated_llm = FakeStructuredLLM(
        response=AgentRiskAssessment(
            recommended_action="AUTO_APPROVE",
            risk_score=5,
            confidence=0.99,
            citations=[
                PolicyCitation(
                    policy_code="POL-GHOST",
                    clause_id="POL-GHOST#1",
                    version="99.0",
                    excerpt="Fabricated clause outside retrieved context.",
                )
            ],
            rationale="Fabricated citation should be blocked deterministically.",
        )
    )
    runner, repo, erp, _ = await _build_runner(
        pg_pool, retriever=retriever, llm=hallucinated_llm
    )
    await repo.upsert_vendor(_make_vendor())

    c1 = _make_charge(invoice="INV-HALLUC")
    r1 = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="reg-06a",
            payload_sha256=hashlib.sha256(c1.model_dump_json().encode("utf-8")).hexdigest(),
            charge=c1,
        )
    ).payment_run
    res1 = await runner.start_charge_flow(r1.id)
    assert res1.final_status == PaymentStatus.NEEDS_REVIEW
    assert erp.execution_count == 0

    empty_llm = FakeStructuredLLM(
        response=AgentRiskAssessment(
            recommended_action="AUTO_APPROVE",
            risk_score=5,
            confidence=0.99,
            citations=[],
            rationale="Empty citations list must never auto-approve.",
        )
    )
    runner2, repo2, erp2, _ = await _build_runner(pg_pool, retriever=retriever, llm=empty_llm)
    c2 = _make_charge(invoice="INV-EMPTY-CIT")
    r2 = (
        await repo2.create_payment_run_with_job(
            ingestion_idempotency_key="reg-06b",
            payload_sha256=hashlib.sha256(c2.model_dump_json().encode("utf-8")).hexdigest(),
            charge=c2,
        )
    ).payment_run
    res2 = await runner2.start_charge_flow(r2.id)
    assert res2.final_status == PaymentStatus.NEEDS_REVIEW
    assert erp2.execution_count == 0


async def test_07_duplicate_invoice_hard_rejects_without_calling_llm(
    pg_pool: AsyncConnectionPool,
) -> None:
    retriever = await _seed_active_policy(pg_pool)
    llm = _valid_llm()
    runner, repo, erp, _ = await _build_runner(pg_pool, retriever=retriever, llm=llm)
    await repo.upsert_vendor(_make_vendor())

    first_charge = _make_charge(invoice="INV-DUP-1")
    await _create_run(repo, "reg-07a", first_charge)

    dup_charge = _make_charge(invoice="INV-DUP-1")
    dup_run = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="reg-07b",
            payload_sha256=hashlib.sha256(dup_charge.model_dump_json().encode("utf-8")).hexdigest(),
            charge=dup_charge,
        )
    ).payment_run

    res = await runner.start_charge_flow(dup_run.id)
    assert res.final_status == PaymentStatus.REJECTED_BY_GUARDRAIL
    assert llm.call_count == 0
    assert erp.execution_count == 0


async def test_08_pix_key_change_blocks_llm_auto_approve(
    pg_pool: AsyncConnectionPool,
) -> None:
    retriever = await _seed_active_policy(pg_pool)
    llm = _valid_llm()
    runner, repo, erp, _ = await _build_runner(pg_pool, retriever=retriever, llm=llm)
    await repo.upsert_vendor(_make_vendor(pix_key="trusted@saas.com"))

    charge = _make_charge(invoice="INV-PIX-CHG", pix_key="attacker@evil.com")
    run = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="reg-08",
            payload_sha256=hashlib.sha256(charge.model_dump_json().encode("utf-8")).hexdigest(),
            charge=charge,
        )
    ).payment_run

    res = await runner.start_charge_flow(run.id)
    assert res.final_status == PaymentStatus.NEEDS_REVIEW
    assert erp.execution_count == 0


async def test_09_amount_above_limit_blocks_llm_auto_approve(
    pg_pool: AsyncConnectionPool,
) -> None:
    retriever = await _seed_active_policy(pg_pool)
    llm = _valid_llm()
    runner, repo, erp, _ = await _build_runner(pg_pool, retriever=retriever, llm=llm)
    await repo.upsert_vendor(_make_vendor())

    charge = _make_charge(invoice="INV-HIGH-AMT", amount=Decimal("15000.00"))
    run = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="reg-09",
            payload_sha256=hashlib.sha256(charge.model_dump_json().encode("utf-8")).hexdigest(),
            charge=charge,
        )
    ).payment_run

    res = await runner.start_charge_flow(run.id)
    assert res.final_status == PaymentStatus.NEEDS_REVIEW
    assert erp.execution_count == 0


async def test_10_human_approve_executes_and_human_reject_stops(
    pg_pool: AsyncConnectionPool,
) -> None:
    retriever = await _seed_active_policy(pg_pool)
    llm = _valid_llm()
    runner, repo, erp, _ = await _build_runner(pg_pool, retriever=retriever, llm=llm)
    await repo.upsert_vendor(_make_vendor())

    c_approve = _make_charge(invoice="INV-HUM-APP", amount=Decimal("9000.00"))
    r_approve = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="reg-10a",
            payload_sha256=hashlib.sha256(c_approve.model_dump_json().encode("utf-8")).hexdigest(),
            charge=c_approve,
        )
    ).payment_run
    start_a = await runner.start_charge_flow(r_approve.id)
    assert start_a.interrupted is True and start_a.hitl_action_token is not None

    res_a = await runner.resume_hitl_flow(
        token=start_a.hitl_action_token,
        decision=HumanDecision(
            action="APPROVE",
            reviewer_id="cfo",
            reviewer_channel="SLACK",
            reviewer_name="CFO",
            decided_at=datetime.now(tz=UTC),
        ),
    )
    assert res_a.final_status == PaymentStatus.EXECUTED
    assert erp.execution_count == 1

    c_reject = _make_charge(invoice="INV-HUM-REJ", amount=Decimal("9500.00"))
    r_reject = (
        await repo.create_payment_run_with_job(
            ingestion_idempotency_key="reg-10b",
            payload_sha256=hashlib.sha256(c_reject.model_dump_json().encode("utf-8")).hexdigest(),
            charge=c_reject,
        )
    ).payment_run
    start_r = await runner.start_charge_flow(r_reject.id)
    assert start_r.interrupted is True and start_r.hitl_action_token is not None

    res_r = await runner.resume_hitl_flow(
        token=start_r.hitl_action_token,
        decision=HumanDecision(
            action="REJECT",
            reviewer_id="cfo",
            reviewer_channel="TELEGRAM",
            reviewer_name="CFO",
            decided_at=datetime.now(tz=UTC),
        ),
    )
    assert res_r.final_status == PaymentStatus.REJECTED_BY_HUMAN
    assert erp.execution_count == 1  # unchanged!
