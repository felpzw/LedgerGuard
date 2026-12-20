CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 1. Vendors and bank/Pix history
CREATE TABLE IF NOT EXISTS vendors (
    vendor_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    tax_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'BLOCKED', 'INACTIVE')),
    denylisted BOOLEAN NOT NULL DEFAULT FALSE,
    payment_method TEXT NOT NULL CHECK (payment_method IN ('PIX', 'TED', 'IBAN')),
    pix_key TEXT,
    iban TEXT,
    bank_code TEXT,
    branch TEXT,
    account_number TEXT,
    bank_updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS vendor_bank_history (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    vendor_id TEXT NOT NULL REFERENCES vendors(vendor_id),
    payment_method TEXT NOT NULL CHECK (payment_method IN ('PIX', 'TED', 'IBAN')),
    pix_key TEXT,
    iban TEXT,
    bank_code TEXT,
    branch TEXT,
    account_number TEXT,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    changed_by TEXT NOT NULL DEFAULT 'SYSTEM'
);

CREATE INDEX IF NOT EXISTS idx_vendor_bank_history_vendor_changed
    ON vendor_bank_history (vendor_id, changed_at DESC);

-- 2. Payment runs (dual idempotency: ingestion and execution)
CREATE TABLE IF NOT EXISTS payment_runs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    thread_id TEXT NOT NULL UNIQUE,
    ingestion_idempotency_key TEXT NOT NULL UNIQUE,
    execution_idempotency_key TEXT NOT NULL UNIQUE,
    external_event_id TEXT NOT NULL,
    vendor_id TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    currency CHAR(3) NOT NULL DEFAULT 'BRL',
    status TEXT NOT NULL CHECK (
        status IN (
            'RECEIVED',
            'REJECTED_BY_GUARDRAIL',
            'AUTO_APPROVED',
            'NEEDS_REVIEW',
            'APPROVED_BY_HUMAN',
            'REJECTED_BY_HUMAN',
            'EXECUTED',
            'EXECUTION_FAILED'
        )
    ),
    fail_closed_reason TEXT,
    erp_transaction_id TEXT,
    payload_sha256 TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_payment_runs_vendor_invoice
    ON payment_runs (vendor_id, invoice_number);

CREATE INDEX IF NOT EXISTS idx_payment_runs_status
    ON payment_runs (status);

-- 3. Policy chunks (pgvector + strict temporal validity)
CREATE TABLE IF NOT EXISTS policy_chunks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    policy_code TEXT NOT NULL,
    clause_id TEXT NOT NULL,
    version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'SUPERSEDED', 'REVOKED')),
    effective_from DATE NOT NULL,
    effective_to DATE,
    content TEXT NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    embedding vector(1536) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (policy_code, clause_id, version)
);

CREATE INDEX IF NOT EXISTS idx_policy_chunks_validity
    ON policy_chunks (status, effective_from, effective_to);

CREATE INDEX IF NOT EXISTS idx_policy_chunks_embedding_hnsw
    ON policy_chunks USING hnsw (embedding vector_cosine_ops);

-- 4. Single-use opaque HITL action tokens (<= 32 bytes for Telegram callback_data <= 64 bytes)
CREATE TABLE IF NOT EXISTS hitl_action_tokens (
    token TEXT PRIMARY KEY CHECK (octet_length(token) <= 32),
    payment_run_id UUID NOT NULL REFERENCES payment_runs(id),
    thread_id TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ,
    consumed_by TEXT,
    consumed_action TEXT CHECK (consumed_action IN ('APPROVE', 'REJECT')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_hitl_action_tokens_thread
    ON hitl_action_tokens (thread_id);

-- 5. Transactional async job queue (FOR UPDATE SKIP LOCKED)
CREATE TABLE IF NOT EXISTS async_jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    job_type TEXT NOT NULL CHECK (job_type IN ('PROCESS_CHARGE', 'RESUME_HITL')),
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (
        status IN ('PENDING', 'PROCESSING', 'DONE', 'DEAD_LETTER')
    ),
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    locked_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_async_jobs_pending
    ON async_jobs (status, available_at, created_at);

-- 6. Append-only immutable audit trail
CREATE TABLE IF NOT EXISTS audit_events (
    seq BIGSERIAL PRIMARY KEY,
    payment_run_id UUID NOT NULL REFERENCES payment_runs(id),
    thread_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    actor_type TEXT NOT NULL CHECK (actor_type IN ('SYSTEM', 'GUARDRAIL', 'AGENT', 'HUMAN', 'ERP')),
    actor_id TEXT NOT NULL,
    decision_snapshot JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_events_payment_run
    ON audit_events (payment_run_id, seq);

CREATE INDEX IF NOT EXISTS idx_audit_events_thread
    ON audit_events (thread_id, seq);

CREATE OR REPLACE FUNCTION prevent_audit_mutation()
RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only and cannot be modified or deleted';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_audit_events_immutable ON audit_events;
CREATE TRIGGER trg_audit_events_immutable
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION prevent_audit_mutation();
