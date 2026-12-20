from __future__ import annotations

import json
import logging
import warnings
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx

from app.cli import build_embedder
from app.config import Settings
from app.domain.enums import GuardrailOutcome, PaymentStatus, ReviewReasonCode
from app.domain.models import (
    AgentRiskAssessment,
    ChargeWebhookPayload,
    GuardrailEvaluation,
    HumanDecision,
    PaymentDestination,
    PolicyCitation,
)
from app.graph.serde import build_checkpoint_serde
from app.observability import JsonPiiSanitizingFormatter, correlation_id_ctx, thread_id_ctx
from app.rag.embeddings import OpenAIEmbeddingProvider
from app.rag.schemas import EMBEDDING_DIMENSIONS, DeterministicHashEmbeddingProvider, PolicyChunk


async def test_openai_embedding_provider_calls_api_and_validates_dims() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        return httpx.Response(
            200,
            json={"data": [{"embedding": [0.01] * EMBEDDING_DIMENSIONS}]},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = OpenAIEmbeddingProvider(
            api_key="sk-test-key",
            model="text-embedding-3-small",
            base_url="https://api.openai.com/v1",
            client=client,
        )
        vec = await provider.embed("active SaaS policy")

    assert len(vec) == EMBEDDING_DIMENSIONS
    assert captured["url"] == "https://api.openai.com/v1/embeddings"
    assert captured["auth"] == "Bearer sk-test-key"


def test_build_embedder_selects_openai_when_api_key_set() -> None:
    assert isinstance(
        build_embedder(Settings(app_env="test", llm_api_key="")),
        DeterministicHashEmbeddingProvider,
    )
    assert isinstance(
        build_embedder(Settings(app_env="test", llm_api_key="sk-real-key")),
        OpenAIEmbeddingProvider,
    )


def test_json_pii_sanitizing_formatter_redacts_pii_and_includes_correlation() -> None:
    formatter = JsonPiiSanitizingFormatter()
    tok_c = correlation_id_ctx.set("cid-123")
    tok_t = thread_id_ctx.set("charge-456")
    try:
        record = logging.LogRecord(
            name="ledgerguard.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg=(
                "Processing CPF 123.456.789-01 CNPJ 12.345.678/0001-90 "
                "pix financeiro@empresa.com.br"
            ),
            args=(),
            exc_info=None,
        )
        rendered = formatter.format(record)
    finally:
        correlation_id_ctx.reset(tok_c)
        thread_id_ctx.reset(tok_t)

    data = json.loads(rendered)
    assert data["correlation_id"] == "cid-123"
    assert data["thread_id"] == "charge-456"
    assert "123.456.789-01" not in data["message"]
    assert "12.345.678/0001-90" not in data["message"]
    assert "financeiro@empresa.com.br" not in data["message"]


def test_checkpoint_serde_allowlist_roundtrips_without_warnings() -> None:
    serde = build_checkpoint_serde()
    payload = {
        "charge": ChargeWebhookPayload(
            external_event_id="evt-serde-1",
            vendor_id="v-1",
            vendor_name="Vendor",
            vendor_tax_id="12.345.678/0001-90",
            invoice_number="INV-1",
            cost_center="CC-IT",
            category="SAAS",
            amount=Decimal("100.50"),
            currency="BRL",
            issue_date=date(2026, 12, 1),
            due_date=date(2026, 12, 30),
            destination=PaymentDestination(method="PIX", pix_key="a@b.com"),
        ),
        "guardrail": GuardrailEvaluation(overall_outcome=GuardrailOutcome.PASS, findings=[]),
        "policy": PolicyChunk(
            policy_code="POL-1",
            clause_id="POL-1#1",
            version="2026.1",
            status="ACTIVE",
            effective_from=date(2026, 1, 1),
            content="Valid policy text for testing serde.",
            similarity=0.99,
        ),
        "assessment": AgentRiskAssessment(
            recommended_action="AUTO_APPROVE",
            risk_score=5,
            confidence=0.99,
            citations=[
                PolicyCitation(
                    policy_code="POL-1",
                    clause_id="POL-1#1",
                    version="2026.1",
                    excerpt="Valid policy text",
                )
            ],
            rationale="Valid policy citation check during serde roundtrip.",
        ),
        "human": HumanDecision(
            action="APPROVE",
            reviewer_id="u1",
            reviewer_channel="SLACK",
            reviewer_name="CFO",
            decided_at=datetime(2026, 12, 20, tzinfo=UTC),
        ),
        "status": PaymentStatus.EXECUTED,
        "reason": ReviewReasonCode.AMOUNT_ABOVE_AUTO_LIMIT,
    }

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        encoded = serde.dumps_typed(payload)
        decoded = serde.loads_typed(encoded)

    unregistered = [w for w in caught if "unregistered type" in str(w.message).lower()]
    assert unregistered == []
    assert decoded["status"] == PaymentStatus.EXECUTED
    assert decoded["charge"].amount == Decimal("100.50")
