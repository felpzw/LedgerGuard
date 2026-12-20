# LedgerGuard — Arquitetura do Sistema

**Projeto:** LedgerGuard (*Agente Fin — Triagem e Controle de Auto-Pagamento*)  
**Paradigma:** Arquitetura Híbrida (Determinística + Agêntica), Orientada a Eventos e **Fail-Closed**  
**Runtime:** Python 3.12 (`python:3.12-slim`), FastAPI, LangGraph, PostgreSQL 16 + `pgvector`

---

## 1. Princípios Arquiteturais Inegociáveis

1. **Fail-Closed Absoluto:** Nenhuma exceção de infraestrutura, timeout de LLM, falha no `pgvector`, resposta fora do schema Pydantic ou ausência de citação válida pode resultar em `AUTO_APPROVED`. Todo erro converge obrigatoriamente para `NEEDS_REVIEW`.
2. **Ingestão Assíncrona Não-Bloqueante (`202 Accepted`):** O endpoint de webhook nunca executa RAG ou inferência de LLM na thread HTTP. Ele valida a assinatura HMAC, garante idempotência de ingestão, persiste o trabalho na mesma transação do banco e responde `202 Accepted`.
3. **Dupla Idempotência:**
   - **Idempotência de Ingestão:** Garante que reenvios do webhook não criem múltiplas execuções de pagamento (`ingestion_idempotency_key`).
   - **Idempotência de Execução:** Garante que retries do worker ou do conector ERP nunca liquidem a mesma cobrança duas vezes (`execution_idempotency_key`).
4. **Pureza no `interrupt()` (LangGraph):** O nó que invoca `interrupt()` é estritamente puro (zero chamadas HTTP, zero envio de mensagens, zero gravações). Todo efeito colateral de notificação ocorre em um nó anterior idempotente.
5. **Lock Estrito por `thread_id`:** Toda retomada via `Command(resume=...)` adquire lock transacional/advisory por `thread_id` no PostgreSQL, impedindo *race conditions* por cliques simultâneos no Telegram/Slack.
6. **Zero PII em Claro em Chat e Logs:** CPF, CNPJ, chaves Pix e IBAN são mascarados antes de deixar a camada de domínio rumo a notificadores, logs estruturados ou prompts externos.

---

## 2. Topologia e Fluxo de Ponta a Ponta

```mermaid
flowchart LR
    EXT[Emissor / ERP Webhook] -->|POST + HMAC-SHA256| API[FastAPI Ingestion API]
    API -->|TX: payment_runs + job_queue| PG[(PostgreSQL 16\nRelacional + pgvector\n+ PostgresSaver)]
    API -->|202 Accepted| EXT

    WRK[Async Worker Pool] -->|SELECT FOR UPDATE SKIP LOCKED| PG
    WRK --> LG[LangGraph Runtime\nAgente Fin]
    LG <-->|Checkpoints & RAG| PG
    LG -->|Alerta Mascarado| BOT[Telegram / Slack Adapter]
    LG -->|Idempotent Pay| ERP[ERP Payment Adapter]

    HUM[Aprovador Financeiro] -->|Clique Botão| BOT
    BOT -->|Webhook Callback Assinado| API
    API -->|Enfileira Resume + Lock thread_id| PG
```

### Componentes de Runtime (Docker / Cloud Run / ECS)

| Serviço | Imagem Base | Responsabilidade | Escala |
|---|---|---|---|
| `ledgerguard-api` | `python:3.12-slim` | Ingestão HMAC, webhook Telegram/Slack, `/healthz`, `/readyz` | Horizontal stateless |
| `ledgerguard-worker` | `python:3.12-slim` | Consumo da fila assíncrona, execução e retomada do LangGraph | Horizontal com `SKIP LOCKED` |
| `postgres` | `pgvector/pgvector:pg16` | Dados relacionais, fila transacional, auditoria imutável, `PostgresSaver`, vetores RAG | Gerenciado (Cloud SQL / RDS) |

> **Decisão sobre Fila Assíncrona:** A interface `TaskQueuePort` em `app/adapters/` desacopla o enfileiramento. A implementação padrão usa **Transactional Outbox / Fila em PostgreSQL (`SELECT ... FOR UPDATE SKIP LOCKED`)**, garantindo atomicidade entre persistência da cobrança e criação do job sem exigir Redis/RabbitMQ no MVP. Em produção de alto volume, o adapter pode ser trocado por **Cloud Tasks**, **Pub/Sub** ou **AWS SQS** sem alterar domínio ou grafo.

---

## 3. Estrutura do Repositório

```text
ledgerguard/
├── ARCHITECTURE.md
├── DOMAIN.md
├── AGENTS.md
├── pyproject.toml
├── Dockerfile
├── docker-compose.yml
├── app/
│   ├── main.py                      # Bootstrap FastAPI, lifespan, DI container
│   ├── config.py                    # Pydantic BaseSettings (env / Secret Manager)
│   ├── api/
│   │   ├── routes_webhooks.py       # POST /v1/webhooks/charges (HMAC + 202)
│   │   ├── routes_bot.py            # POST /v1/webhooks/telegram | /slack
│   │   ├── routes_health.py         # GET /healthz e /readyz (ping PG + pgvector)
│   │   └── security.py              # Validação HMAC-SHA256 + anti-replay timestamp
│   ├── domain/
│   │   ├── models.py                # Entidades e Value Objects Pydantic v2
│   │   ├── enums.py                 # Status, ReasonCodes, GuardrailVerdicts
│   │   ├── masking.py               # Mascaramento determinístico CPF/CNPJ/Pix/IBAN
│   │   ├── guardrails.py            # Motor determinístico pré-LLM e pós-LLM
│   │   └── ports.py                 # Protocols (ERP, Notifier, PolicyRepo, Queue)
│   ├── rag/
│   │   ├── ingestion.py             # Chunking por cláusula + versionamento/vigência
│   │   ├── retriever.py             # Busca híbrida pgvector filtrada por data vigente
│   │   └── schemas.py               # PolicyChunk, RetrievalResult
│   ├── graph/
│   │   ├── state.py                 # TypedDict / Pydantic LedgerGuardState
│   │   ├── nodes.py                 # Nós do grafo (RAG, risco, gate, HITL puro, ERP)
│   │   ├── builder.py               # Montagem do StateGraph + AsyncPostgresSaver
│   │   └── runner.py                # Execução inicial e retomada com lock thread_id
│   ├── adapters/
│   │   ├── postgres_repo.py         # Repositórios relacionais, locks e auditoria
│   │   ├── postgres_queue.py        # Fila transacional SKIP LOCKED
│   │   ├── erp_adapter.py           # Conector ERP idempotente + mock determinístico
│   │   ├── telegram_adapter.py      # Telegram Bot API (InlineKeyboard + callback)
│   │   └── slack_adapter.py         # Slack Block Kit (interatividade)
│   └── workers/
│       └── main.py                  # Loop assíncrono do worker com graceful shutdown
└── tests/
    ├── conftest.py                  # Fixtures PG/pgvector, mocks determinísticos
    ├── unit/                        # Guardrails, mascaramento, validação de citações
    ├── integration/                 # API HMAC, fluxo LangGraph interrupt/resume, lock
    └── regression/                  # Casos críticos: política expirada, Pix, alçada, duplicidade
```

---

## 4. Persistência em PostgreSQL (`pgvector` + `PostgresSaver` + Auditoria)

### 4.1 Tabelas Principais

| Tabela | Propósito | Invariante Crítico |
|---|---|---|
| `payment_runs` | Estado consolidado de cada cobrança e `thread_id` | `UNIQUE(ingestion_idempotency_key)` e `UNIQUE(execution_idempotency_key)` |
| `vendors` | Cadastro de fornecedores, status e conta/Pix homologada | Histórico de alterações bancárias em `vendor_bank_history` |
| `policy_chunks` | Cláusulas financeiras com vetor `vector(1536)` e vigência | Índice composto `(status, effective_from, effective_to)` + índice HNSW em `embedding` |
| `hitl_action_tokens` | Tokens curtos opacos (≤ 32 bytes) para callbacks Telegram/Slack | `UNIQUE(token)`, `expires_at`, `consumed_at` (uso único) |
| `async_jobs` | Fila transacional de jobs (`PROCESS_CHARGE`, `RESUME_HITL`) | Consumo via `FOR UPDATE SKIP LOCKED` com `max_attempts` e DLQ |
| `audit_events` | Trilha de auditoria **append-only** (imutável) | Trigger/permissão bloqueando `UPDATE` e `DELETE`; cadeia opcional de `payload_hash` |
| `checkpoints*` | Tabelas gerenciadas pelo `AsyncPostgresSaver` do LangGraph | Versionamento de estado por `thread_id` |

### 4.2 DDL de Referência (Núcleo de Idempotência, Vetor e Auditoria)

```sql
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE payment_runs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    thread_id TEXT NOT NULL UNIQUE,
    ingestion_idempotency_key TEXT NOT NULL UNIQUE,
    execution_idempotency_key TEXT NOT NULL UNIQUE,
    vendor_id TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    currency CHAR(3) NOT NULL DEFAULT 'BRL',
    status TEXT NOT NULL,
    fail_closed_reason TEXT,
    payload_sha256 TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE policy_chunks (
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
    UNIQUE (policy_code, clause_id, version)
);

CREATE INDEX idx_policy_chunks_validity
    ON policy_chunks (status, effective_from, effective_to);

CREATE INDEX idx_policy_chunks_embedding_hnsw
    ON policy_chunks USING hnsw (embedding vector_cosine_ops);

CREATE TABLE audit_events (
    seq BIGSERIAL PRIMARY KEY,
    payment_run_id UUID NOT NULL REFERENCES payment_runs(id),
    thread_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    actor_type TEXT NOT NULL CHECK (actor_type IN ('SYSTEM', 'GUARDRAIL', 'AGENT', 'HUMAN', 'ERP')),
    actor_id TEXT NOT NULL,
    decision_snapshot JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Proteção de imutabilidade no banco
CREATE OR REPLACE FUNCTION prevent_audit_mutation() RETURNS trigger AS $$ BEGIN RAISE EXCEPTION 'audit_events is append-only and cannot be modified or deleted'; END; $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_audit_events_immutable
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION prevent_audit_mutation();
```

---

## 5. Segurança, Concorrência e Resiliência

### 5.1 Validação HMAC e Proteção Anti-Replay (API)
- Headers obrigatórios em `POST /v1/webhooks/charges`:
  - `X-LedgerGuard-Signature`: `sha256=<hex_digest>` calculado sobre `f"{timestamp}.{raw_body}"`.
  - `X-LedgerGuard-Timestamp`: Unix epoch em segundos (janela máxima aceita: **300 segundos**).
  - `Idempotency-Key`: chave única do evento enviada pelo emissor.
- Comparação obrigatória com `hmac.compare_digest` (tempo constante).
- Se a `Idempotency-Key` já existir:
  - Com o mesmo `payload_sha256`: retorna `202 Accepted` (idempotente, sem criar novo job).
  - Com `payload_sha256` divergente: retorna `409 Conflict` e registra alerta em auditoria.

### 5.2 Protocolo de Lock na Retomada HITL (`Command(resume=...)`)
1. O usuário clica em **Aprovar** ou **Rejeitar** no Telegram/Slack.
2. O payload do botão carrega apenas um `action_token` opaco (compatível com o limite de 64 bytes do `callback_data` do Telegram).
3. O endpoint `/v1/webhooks/telegram` valida o secret token do Telegram (`X-Telegram-Bot-Api-Secret-Token`) e enfileira um job `RESUME_HITL`.
4. O worker abre transação PostgreSQL e executa:
   - `SELECT pg_advisory_xact_lock(hashtext(thread_id))` (ou `SELECT ... FROM payment_runs WHERE thread_id = $1 FOR UPDATE`).
   - Verifica se `hitl_action_tokens.consumed_at IS NULL` e se `payment_runs.status == 'NEEDS_REVIEW'`.
   - Marca `consumed_at = NOW()` e executa `graph.ainvoke(Command(resume=human_decision), config={"configurable": {"thread_id": thread_id}})`.
5. Cliques duplicados ou simultâneos encontram o token já consumido e recebem resposta benigna ("Decisão já registrada por ..."), sem nunca reexecutar o pagamento.

### 5.3 Gestão de Segredos e Observabilidade
- **Segredos:** `WEBHOOK_HMAC_SECRET`, `DATABASE_URL`, `LLM_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `ERP_API_KEY` injetados exclusivamente via variáveis de ambiente / GCP Secret Manager / AWS Secrets Manager.
- **Logs Estruturados (JSON):** Todos os logs incluem `correlation_id`, `thread_id`, `payment_run_id`, `node_name`, `latency_ms` e passam pelo sanitizador de PII antes da serialização.
