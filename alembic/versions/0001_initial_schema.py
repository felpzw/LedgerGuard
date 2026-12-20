"""Initial LedgerGuard schema (pgvector + append-only audit trail)

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    sql_path = Path(__file__).resolve().parents[2] / "migrations" / "001_init.sql"
    op.execute(sql_path.read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_audit_events_immutable ON audit_events;
        DROP FUNCTION IF EXISTS prevent_audit_mutation();
        DROP TABLE IF EXISTS audit_events;
        DROP TABLE IF EXISTS async_jobs;
        DROP TABLE IF EXISTS hitl_action_tokens;
        DROP TABLE IF EXISTS policy_chunks;
        DROP TABLE IF EXISTS payment_runs;
        DROP TABLE IF EXISTS vendor_bank_history;
        DROP TABLE IF EXISTS vendors;
        """
    )
