from __future__ import annotations

import httpx

from app.rag.schemas import EMBEDDING_DIMENSIONS


class OpenAIEmbeddingProvider:
    """OpenAI-compatible embeddings provider returning 1536-dim vectors for pgvector."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "text-embedding-3-small",
        base_url: str = "https://api.openai.com/v1",
        timeout_seconds: float = 15.0,
        dimensions: int = EMBEDDING_DIMENSIONS,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._dimensions = dimensions
        self._client = client

    async def embed(self, text: str) -> list[float]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, object] = {
            "model": self._model,
            "input": text,
            "dimensions": self._dimensions,
        }
        url = f"{self._base_url}/embeddings"

        if self._client is not None:
            resp = await self._client.post(
                url, json=payload, headers=headers, timeout=self._timeout_seconds
            )
        else:
            async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                resp = await client.post(url, json=payload, headers=headers)

        resp.raise_for_status()
        data = resp.json()
        raw_vector = data["data"][0]["embedding"]
        vector = [float(x) for x in raw_vector]
        if len(vector) != self._dimensions:
            raise ValueError(
                f"Expected embedding with {self._dimensions} dimensions, got {len(vector)}"
            )
        return vector
