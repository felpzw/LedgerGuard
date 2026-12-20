from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import UTC, date, datetime
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.adapters.postgres_repo import PostgresPaymentRepository
from app.config import Settings, get_settings
from app.domain.models import PaymentDestination, VendorRecord
from app.observability import configure_structured_logging
from app.rag.embeddings import OpenAIEmbeddingProvider
from app.rag.ingestion import PolicyIngestor
from app.rag.schemas import DeterministicHashEmbeddingProvider, EmbeddingProvider, PolicyClauseInput

logger = logging.getLogger("ledgerguard.cli")


def build_embedder(settings: Settings) -> EmbeddingProvider:
    if settings.llm_api_key:
        return OpenAIEmbeddingProvider(
            api_key=settings.llm_api_key,
            model=settings.embedding_model,
            base_url=settings.embedding_base_url,
            timeout_seconds=settings.llm_timeout_seconds,
        )
    return DeterministicHashEmbeddingProvider()


async def _seed_demo(settings: Settings) -> None:
    pool = AsyncConnectionPool(
        conninfo=settings.database_url,
        min_size=1,
        max_size=2,
        open=False,
        kwargs={"autocommit": True, "row_factory": dict_row},
    )
    await pool.open(wait=True)
    try:
        repo = PostgresPaymentRepository(pool)
        ingestor = PolicyIngestor(pool, build_embedder(settings))

        demo_vendor = VendorRecord(
            vendor_id="vendor-demo",
            name="Acme Cloud Services",
            tax_id="12.345.678/0001-90",
            status="ACTIVE",
            denylisted=False,
            registered_destination=PaymentDestination(
                method="PIX", pix_key="billing@acmecloud.com"
            ),
            bank_updated_at=datetime(2026, 1, 15, tzinfo=UTC),
        )
        await repo.upsert_vendor(demo_vendor)

        demo_policy = PolicyClauseInput(
            policy_code="POL-FIN-001",
            clause_id="POL-FIN-001#CL-4.2",
            version="2026.1",
            status="ACTIVE",
            effective_from=date(2026, 1, 1),
            effective_to=date(2026, 12, 31),
            content=(
                "category:SAAS cost_center:CC-ENG currency:BRL recurring cloud software "
                "and SaaS invoices up to BRL 5000.00 from active verified vendors may be "
                "auto-approved when no bank/Pix change occurred in the last 7 days."
            ),
            metadata={"categories": ["SAAS", "CLOUD"], "cost_centers": ["CC-ENG", "CC-IT"]},
        )
        await ingestor.upsert_clause(demo_policy)
        logger.info(
            "Seeded demo vendor=%s and policy=%s",
            demo_vendor.vendor_id,
            demo_policy.clause_id,
        )
    finally:
        await pool.close()


async def _seed_records(
    settings: Settings,
    *,
    vendors: list[VendorRecord],
    policies: list[PolicyClauseInput],
) -> None:
    pool = AsyncConnectionPool(
        conninfo=settings.database_url,
        min_size=1,
        max_size=2,
        open=False,
        kwargs={"autocommit": True, "row_factory": dict_row},
    )
    await pool.open(wait=True)
    try:
        repo = PostgresPaymentRepository(pool)
        ingestor = PolicyIngestor(pool, build_embedder(settings))

        for vendor in vendors:
            await repo.upsert_vendor(vendor)
        if vendors:
            logger.info("Seeded %d vendors", len(vendors))

        if policies:
            count = await ingestor.upsert_many(policies)
            logger.info("Seeded %d policies", count)
    finally:
        await pool.close()


def main() -> None:
    settings = get_settings()
    configure_structured_logging(settings.log_level)

    parser = argparse.ArgumentParser(description="LedgerGuard administration CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("seed-demo", help="Insert sample active vendor and policy clause")

    seed_file = sub.add_parser("seed-file", help="Load vendors and/or policies from JSON files")
    seed_file.add_argument("--vendors", type=Path, default=None)
    seed_file.add_argument("--policies", type=Path, default=None)

    args = parser.parse_args()
    if args.command == "seed-demo":
        asyncio.run(_seed_demo(settings))
    elif args.command == "seed-file":
        vendors: list[VendorRecord] = []
        policies: list[PolicyClauseInput] = []
        if args.vendors is not None:
            raw_vendors = json.loads(args.vendors.read_text(encoding="utf-8"))
            vendors = [VendorRecord.model_validate(item) for item in raw_vendors]
        if args.policies is not None:
            raw_policies = json.loads(args.policies.read_text(encoding="utf-8"))
            policies = [PolicyClauseInput.model_validate(item) for item in raw_policies]
        asyncio.run(_seed_records(settings, vendors=vendors, policies=policies))


if __name__ == "__main__":
    main()
