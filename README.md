# LedgerGuard

**Agente Fin — Triagem e Controle de Auto-Pagamento (*Fail-Closed*)**

[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-async-009688.svg)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-HITL-1c3c3c.svg)](https://langchain-ai.github.io/langgraph/)
[![PostgreSQL 16 + pgvector](https://img.shields.io/badge/PostgreSQL-16%20%2B%20pgvector-336791.svg)](https://github.com/pgvector/pgvector)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Sistema híbrido (determinístico + agêntico) para triagem de cobranças, validação de políticas financeiras vigentes via RAG com citação obrigatória, aprovação humana (*Human-in-the-Loop* via Telegram/Slack) e liquidação idempotente com trilha de auditoria imutável.

---

## Principais Invariantes (*Fail-Closed*)

- **Fail-Closed Absoluto:** qualquer erro no `pgvector`, timeout de LLM, resposta fora do schema Pydantic, política expirada/inexistente ou citação inválida resulta sempre em `NEEDS_REVIEW` — nunca em `AUTO_APPROVED`.
- **Guardrails Determinísticos Pré-LLM (`GR-001` a `GR-006`):** duplicidade de fatura, fornecedor inativo/bloqueado, sanidade monetária (`Decimal` / centavos), troca de chave Pix/conta bancária, alçada de auto-pagamento e janela de vencimento anômala.
- **RAG Temporal + Gate de Citações:** busca vetorial em `pgvector` (HNSW) filtrando obrigatoriamente `status = 'ACTIVE'` e data de vigência válida; gate pós-LLM confere literalmente `(policy_code, clause_id, version)` contra os chunks recuperados.
- **HITL Puro e Idempotente:** notificação (`dispatch_hitl_alert`) separada do nó `await_human_decision` (100% puro usando `interrupt()`), com lock transacional por `thread_id` (`pg_advisory_xact_lock`) e tokens opacos de uso único (`<= 32` bytes).
- **Dupla Idempotência e Auditoria Imutável:** `ingestion_idempotency_key` no webhook (`202` / `409`), `execution_idempotency_key` no ERP, fila `FOR UPDATE SKIP LOCKED` e tabela `audit_events` *append-only* protegida por trigger PostgreSQL.
- **Zero PII em Claro:** CPF, CNPJ, chaves Pix e IBAN mascarados antes de sair do domínio para Telegram, Slack, prompts ou logs estruturados JSON.

---

## Fluxo de Ponta a Ponta

```mermaid
flowchart LR
    EXT[Emissor / ERP] -->|POST + HMAC-SHA256| API[FastAPI Ingestion API]
    API -->|TX: payment_runs + async_jobs| PG[(PostgreSQL 16\n+ pgvector + Saver)]
    API -->|202 Accepted| EXT

    WRK[Async Worker] -->|SKIP LOCKED| PG
    WRK --> LG[LangGraph Agente Fin]
    LG <-->|Checkpoints & RAG| PG
    LG -->|Alerta Mascarado| BOT[Telegram / Slack]
    LG -->|Idempotent Pay| ERP[ERP Payment Adapter]

    HUM[Aprovador] -->|Botão Aprovar/Rejeitar| BOT
    BOT -->|Webhook Callback| API
```

---

## Quickstart Local

### 1. Configurar variáveis de ambiente
```bash
cp .env.example .env
```
Edite `.env` com seus segredos (principalmente `WEBHOOK_HMAC_SECRET`, `ADMIN_API_KEY` e, opcionalmente, `LLM_API_KEY` e credenciais do Telegram/Slack).

### 2. Subir PostgreSQL + `pgvector`
```bash
docker compose up -d postgres
```

### 3. Instalar dependências (Python 3.12)
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 4. Executar migrações (Alembic)
```bash
alembic upgrade head
```

### 5. Popular fornecedor e política de exemplo (CLI)
```bash
python -m app.cli seed-demo
# Ou a partir de arquivos JSON:
python -m app.cli seed-file --vendors vendors.json --policies policies.json
```

### 6. Subir API e Worker
```bash
# Terminal 1 — API FastAPI
uvicorn app.main:app --reload --port 8000

# Terminal 2 — Worker LangGraph assíncrono
python -m app.workers.main
```

---

## Configuração Rápida de HITL (Telegram / Slack)

### Telegram
Defina no `.env`:
```env
TELEGRAM_BOT_TOKEN=<seu-bot-token>
TELEGRAM_CHAT_ID=<id-do-grupo-ou-usuario>
TELEGRAM_WEBHOOK_SECRET=<segredo-aleatorio>
```
Registre o webhook apontando para sua URL pública (ex.: ngrok ou Cloud Run):
```bash
curl -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/setWebhook" \
  -H "Content-Type: application/json" \
  -d "{\"url\": \"https://<sua-url>/v1/webhooks/telegram\", \"secret_token\": \"${TELEGRAM_WEBHOOK_SECRET}\"}"
```
Ao clicar em **Aprovar** ou **Rejeitar**, o worker adquire o lock por `thread_id`, consome o token de uso único, retoma o grafo via `Command(resume=...)` e responde via `answerCallbackQuery` confirmando a decisão (ou informando que já foi registrada em cliques duplicados).

### Slack
Defina `SLACK_BOT_TOKEN`, `SLACK_CHANNEL_ID` e `SLACK_SIGNING_SECRET` no `.env` e aponte a Interactivity URL do app Slack para `POST /v1/webhooks/slack`.

---

## Exemplo de Ingestão Assinada (HMAC-SHA256)

```bash
SECRET="dev-insecure-hmac-secret-change-me"
TS=$(date +%s)
BODY='{"external_event_id":"evt-001","vendor_id":"vendor-demo","vendor_name":"Acme Cloud Services","vendor_tax_id":"12.345.678/0001-90","invoice_number":"INV-2026-001","cost_center":"CC-ENG","category":"SAAS","amount":"1500.00","currency":"BRL","issue_date":"2026-12-20","due_date":"2026-12-30","destination":{"method":"PIX","pix_key":"billing@acmecloud.com"},"description":"recurring cloud software"}'
SIG="sha256=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | awk '{print $2}')"

curl -i -X POST http://localhost:8000/v1/webhooks/charges \
  -H "Content-Type: application/json" \
  -H "X-LedgerGuard-Timestamp: ${TS}" \
  -H "X-LedgerGuard-Signature: ${SIG}" \
  -H "Idempotency-Key: idem-001" \
  -d "$BODY"
```

---

## Endpoints Principais

| Método | Rota | Descrição |
|---|---|---|
| `GET` | `/healthz` | Liveness probe |
| `GET` | `/readyz` | Readiness probe (PostgreSQL + `pgvector`) |
| `POST` | `/v1/webhooks/charges` | Ingestão HMAC-SHA256 + anti-replay 300s (`202 Accepted` / `409 Conflict`) |
| `POST` | `/v1/webhooks/telegram` | Callback interativo Telegram (`RESUME_HITL`) |
| `POST` | `/v1/webhooks/slack` | Callback interativo Slack Block Kit (`RESUME_HITL`) |
| `POST` | `/v1/admin/vendors` | Cadastro/atualização de fornecedor (`X-Admin-Api-Key`) |
| `POST` | `/v1/admin/policies` | Ingestão versionada de políticas no `pgvector` (`X-Admin-Api-Key`) |

---

## Observabilidade e Embeddings

- **Logs Estruturados (JSON):** sanitização automática de PII e propagação de `correlation_id` (`X-Correlation-ID`), `thread_id` e `payment_run_id`.
- **Embeddings:** usa `OpenAIEmbeddingProvider` (`EMBEDDING_MODEL`, padrão `text-embedding-3-small`) quando `LLM_API_KEY` está definido; sem chave, faz fallback para `DeterministicHashEmbeddingProvider` em desenvolvimento/testes.
- **Checkpoints Seguros:** `AsyncPostgresSaver` configurado com allowlist explícita de `msgpack` (`app/graph/serde.py`).

---

## Documentação de Referência

- [`ARCHITECTURE.md`](ARCHITECTURE.md) — Topologia, concorrência, persistência e segurança.
- [`DOMAIN.md`](DOMAIN.md) — Enums, modelos Pydantic v2, guardrails `GR-001`..`GR-006` e mascaramento de PII.
- [`AGENTS.md`](AGENTS.md) — Máquina de estados LangGraph, protocolo de citações e diretrizes de implementação.

---

## Quality Gates

```bash
ruff check .
mypy --strict app
pytest -q -W default
```

## Licença

Distribuído sob a licença **MIT**. Consulte o arquivo [`LICENSE`](LICENSE) para mais detalhes.
