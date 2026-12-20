from __future__ import annotations

from datetime import date

from psycopg_pool import AsyncConnectionPool

from app.rag.ingestion import PolicyIngestor
from app.rag.retriever import PgVectorPolicyRetriever
from app.rag.schemas import DeterministicHashEmbeddingProvider, PolicyClauseInput


async def test_retriever_returns_only_active_valid_clauses(
    pg_pool: AsyncConnectionPool,
) -> None:
    embedder = DeterministicHashEmbeddingProvider()
    ingestor = PolicyIngestor(pg_pool, embedder)
    retriever = PgVectorPolicyRetriever(pg_pool, embedder)

    shared_text = (
        "Auto approval allowed for recurring CLOUD SaaS invoices under BRL 5000 "
        "from verified active vendors."
    )
    clauses = [
        PolicyClauseInput(
            policy_code="POL-FIN-001",
            clause_id="POL-FIN-001#ACTIVE",
            version="2026.1",
            status="ACTIVE",
            effective_from=date(2026, 1, 1),
            effective_to=date(2026, 12, 31),
            content=shared_text,
            metadata={"categories": ["CLOUD", "SAAS"]},
        ),
        PolicyClauseInput(
            policy_code="POL-FIN-001",
            clause_id="POL-FIN-001#EXPIRED",
            version="2025.1",
            status="ACTIVE",
            effective_from=date(2025, 1, 1),
            effective_to=date(2025, 12, 31),
            content=shared_text,
        ),
        PolicyClauseInput(
            policy_code="POL-FIN-001",
            clause_id="POL-FIN-001#FUTURE",
            version="2027.1",
            status="ACTIVE",
            effective_from=date(2027, 1, 1),
            effective_to=None,
            content=shared_text,
        ),
        PolicyClauseInput(
            policy_code="POL-FIN-001",
            clause_id="POL-FIN-001#REVOKED",
            version="2026.0",
            status="REVOKED",
            effective_from=date(2026, 1, 1),
            effective_to=None,
            content=shared_text,
        ),
        PolicyClauseInput(
            policy_code="POL-FIN-001",
            clause_id="POL-FIN-001#SUPERSEDED",
            version="2026.0b",
            status="SUPERSEDED",
            effective_from=date(2026, 1, 1),
            effective_to=None,
            content=shared_text,
        ),
    ]
    await ingestor.upsert_many(clauses)

    results = await retriever.retrieve_active(
        query_text=shared_text,
        ref_date=date(2026, 12, 20),
        category="CLOUD",
        top_k=5,
        min_similarity=0.65,
    )
    assert [c.clause_id for c in results] == ["POL-FIN-001#ACTIVE"]
    assert results[0].similarity >= 0.99


async def test_retriever_enforces_min_similarity_floor(pg_pool: AsyncConnectionPool) -> None:
    embedder = DeterministicHashEmbeddingProvider()
    ingestor = PolicyIngestor(pg_pool, embedder)
    retriever = PgVectorPolicyRetriever(pg_pool, embedder)

    await ingestor.upsert_clause(
        PolicyClauseInput(
            policy_code="POL-FIN-002",
            clause_id="POL-FIN-002#TRAVEL",
            version="2026.1",
            status="ACTIVE",
            effective_from=date(2026, 1, 1),
            effective_to=None,
            content="Executive travel reimbursement airfare hotel per diem guidelines.",
        )
    )

    results = await retriever.retrieve_active(
        query_text="Kubernetes GPU cluster invoice",
        ref_date=date(2026, 12, 20),
        top_k=5,
        min_similarity=0.65,
    )
    assert results == []
