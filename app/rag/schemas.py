from __future__ import annotations

import hashlib
import math
import re
from datetime import date
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.domain.ports import PolicyChunkDTO

EMBEDDING_DIMENSIONS = 1536
_TOKEN_RE = re.compile(r"[a-z0-9_]+")


class PolicyChunk(PolicyChunkDTO):
    """Policy chunk returned by temporal pgvector retrieval."""


class PolicyClauseInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_code: str = Field(min_length=2, max_length=64)
    clause_id: str = Field(min_length=2, max_length=128)
    version: str = Field(min_length=1, max_length=32)
    status: Literal["ACTIVE", "SUPERSEDED", "REVOKED"] = "ACTIVE"
    effective_from: date
    effective_to: date | None = None
    content: str = Field(min_length=10)
    metadata: dict[str, object] = Field(default_factory=dict)


class RetrievalResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    chunks: list[PolicyChunk] = Field(default_factory=list)
    query_text: str
    ref_date: date
    min_similarity: float


class EmbeddingProvider(Protocol):
    async def embed(self, text: str) -> list[float]: ...


def format_pgvector(vector: list[float]) -> str:
    if len(vector) != EMBEDDING_DIMENSIONS:
        raise ValueError(f"Expected {EMBEDDING_DIMENSIONS} dims, got {len(vector)}")
    return "[" + ",".join(f"{v:.8f}" for v in vector) + "]"


class DeterministicHashEmbeddingProvider:
    """Deterministic bag-of-tokens hash embedder (1536 dims) for tests and local dev."""

    def __init__(self, dimensions: int = EMBEDDING_DIMENSIONS) -> None:
        self._dimensions = dimensions

    async def embed(self, text: str) -> list[float]:
        vec = [0.0] * self._dimensions
        tokens = _TOKEN_RE.findall(text.lower())
        if not tokens:
            vec[0] = 1.0
            return vec

        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "big") % self._dimensions
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vec[idx] += sign

        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0.0:
            vec[0] = 1.0
            return vec
        return [v / norm for v in vec]
