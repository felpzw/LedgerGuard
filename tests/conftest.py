from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

DEFAULT_TEST_DATABASE_URL = (
    "postgresql://ledgerguard:ledgerguard@localhost:5432/ledgerguard_test"
)
_MIGRATION_SQL = (
    Path(__file__).resolve().parents[1] / "migrations" / "001_init.sql"
).read_text(encoding="utf-8")
_MIGRATION_APPLIED = False


def get_test_database_url() -> str:
    return os.getenv("TEST_DATABASE_URL") or os.getenv(
        "DATABASE_URL", DEFAULT_TEST_DATABASE_URL
    )


@pytest.fixture
async def pg_pool() -> AsyncIterator[AsyncConnectionPool]:
    global _MIGRATION_APPLIED
    url = get_test_database_url()
    pool = AsyncConnectionPool(
        conninfo=url,
        min_size=1,
        max_size=10,
        open=False,
        kwargs={"autocommit": True, "row_factory": dict_row},
    )
    await pool.open(wait=True)
    try:
        async with pool.connection() as conn:
            if not _MIGRATION_APPLIED:
                await conn.execute(_MIGRATION_SQL)
                _MIGRATION_APPLIED = True

            await conn.execute(
                """
                TRUNCATE TABLE
                    audit_events,
                    hitl_action_tokens,
                    async_jobs,
                    vendor_bank_history,
                    vendors,
                    policy_chunks,
                    payment_runs
                RESTART IDENTITY CASCADE
                """
            )
        yield pool
    finally:
        await pool.close()
