from __future__ import annotations

from collections.abc import Sequence

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.rag.schemas import EmbeddingProvider, PolicyClauseInput, format_pgvector


class PolicyIngestor:
    """Ingests and versions policy clauses into pgvector."""

    def __init__(self, pool: AsyncConnectionPool, embedder: EmbeddingProvider) -> None:
        self._pool = pool
        self._embedder = embedder

    async def upsert_clause(self, clause: PolicyClauseInput) -> None:
        embedding = await self._embedder.embed(clause.content)
        vector_literal = format_pgvector(embedding)

        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO policy_chunks (
                    policy_code,
                    clause_id,
                    version,
                    status,
                    effective_from,
                    effective_to,
                    content,
                    metadata,
                    embedding
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s::vector
                )
                ON CONFLICT (policy_code, clause_id, version) DO UPDATE SET
                    status = EXCLUDED.status,
                    effective_from = EXCLUDED.effective_from,
                    effective_to = EXCLUDED.effective_to,
                    content = EXCLUDED.content,
                    metadata = EXCLUDED.metadata,
                    embedding = EXCLUDED.embedding
                """,
                (
                    clause.policy_code,
                    clause.clause_id,
                    clause.version,
                    clause.status,
                    clause.effective_from,
                    clause.effective_to,
                    clause.content,
                    Jsonb(clause.metadata),
                    vector_literal,
                ),
            )

    async def upsert_many(self, clauses: Sequence[PolicyClauseInput]) -> int:
        for clause in clauses:
            await self.upsert_clause(clause)
        return len(clauses)
