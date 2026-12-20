from __future__ import annotations

from datetime import date
from typing import Literal, cast

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.domain.ports import PolicyChunkDTO
from app.rag.schemas import EmbeddingProvider, PolicyChunk, format_pgvector


class PgVectorPolicyRetriever:
    """Retrieves strictly active and temporally valid policy clauses from pgvector."""

    def __init__(self, pool: AsyncConnectionPool, embedder: EmbeddingProvider) -> None:
        self._pool = pool
        self._embedder = embedder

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
        embedding = await self._embedder.embed(query_text)
        vector_literal = format_pgvector(embedding)

        filters = [
            "status = 'ACTIVE'",
            "effective_from <= %s",
            "(effective_to IS NULL OR effective_to >= %s)",
            "(1 - (embedding <=> %s::vector)) >= %s",
        ]
        params: list[object] = [vector_literal, ref_date, ref_date, vector_literal, min_similarity]

        if category:
            filters.append(
                "(NOT (metadata ? 'categories') OR metadata->'categories' @> to_jsonb(%s::text))"
            )
            params.append(category)

        if cost_center:
            filters.append(
                "(NOT (metadata ? 'cost_centers') "
                "OR metadata->'cost_centers' @> to_jsonb(%s::text))"
            )
            params.append(cost_center)

        params.extend([vector_literal, top_k])
        where_clause = " AND ".join(filters)
        query = f"""
            SELECT policy_code,
                   clause_id,
                   version,
                   status,
                   effective_from,
                   effective_to,
                   content,
                   metadata,
                   GREATEST(0.0, LEAST(1.0, 1 - (embedding <=> %s::vector))) AS similarity
            FROM policy_chunks
            WHERE {where_clause}
            ORDER BY embedding <=> %s::vector ASC
            LIMIT %s
        """

        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(query, params)
            rows = await cur.fetchall()

        chunks: list[PolicyChunkDTO] = []
        for row in rows:
            raw_meta = row.get("metadata")
            metadata: dict[str, object] = (
                dict(cast(dict[str, object], raw_meta)) if isinstance(raw_meta, dict) else {}
            )
            chunks.append(
                PolicyChunk(
                    policy_code=str(row["policy_code"]),
                    clause_id=str(row["clause_id"]),
                    version=str(row["version"]),
                    status=cast(Literal["ACTIVE", "SUPERSEDED", "REVOKED"], row["status"]),
                    effective_from=cast(date, row["effective_from"]),
                    effective_to=cast(date | None, row["effective_to"]),
                    content=str(row["content"]),
                    similarity=float(cast(float, row["similarity"])),
                    metadata=metadata,
                )
            )
        return chunks
