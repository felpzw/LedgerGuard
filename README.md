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

## Pré-requisitos e Preflight

- **Python 3.12+**
- **Docker** e **Docker Compose** (plugin `docker compose`)
- **OpenSSL** e **curl** (para testar webhooks assinados)

Antes de subir o ambiente, você pode validar a máquina com o script de pré-verificação:

```bash
bash scripts/preflight.sh
```

---

## Quickstart Local

### 1. Configurar variáveis de ambiente
```bash
cp .env.example .env
```
Edite `.env` com seus segredos (principalmente `WEBHOOK_HMAC_SECRET`, `ADMIN_API_KEY` e, opcionalmente, `LLM_API_KEY`, `ERP_BASE_URL`/`ERP_API_KEY` e credenciais do Telegram/Slack).

### Opção A — Stack completa containerizada (1 comando)
Ideal para testar API, Worker e PostgreSQL + `pgvector` sem instalar Python no host:

```bash
docker compose up -d --build
docker compose exec ledgerguard-api alembic upgrade head
docker compose exec ledgerguard-api python -m app.cli seed-demo
```

### Opção B — Desenvolvimento local (PostgreSQL no Docker + API/Worker no host)

#### 2. Subir PostgreSQL + `pgvector`
```bash
docker compose up -d postgres
```

#### 3. Instalar dependências (Python 3.12)
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

#### 4. Executar migrações (Alembic)
```bash
alembic upgrade head
```

#### 5. Popular fornecedor e política de exemplo (CLI)
```bash
python -m app.cli seed-demo
# Ou a partir de arquivos JSON:
python -m app.cli seed-file --vendors vendors.json --policies policies.json
```

#### 6. Subir API e Worker
```bash
# Terminal 1 — API FastAPI
uvicorn app.main:app --reload --port 8000

# Terminal 2 — Worker LangGraph assíncrono
python -m app.workers.main
```

---

## Modo Local / Fallbacks sem Chaves Externas

O LedgerGuard sobe e executa o fluxo ponta a ponta mesmo sem chaves externas configuradas, preservando o comportamento *fail-closed*:

| Variável não configurada | Componente ativo | Comportamento |
|---|---|---|
| `LLM_API_KEY` | `FakeStructuredLLM` (*fail-closed*) | Lança erro controlado → **sempre** roteia para `NEEDS_REVIEW`. **`AUTO_APPROVED` exige `LLM_API_KEY`.** |
| `LLM_API_KEY` (embeddings) | `DeterministicHashEmbeddingProvider` | Gera vetores determinísticos de 1536 dimensões localmente para busca no `pgvector` (sem custo de API). |
| `ERP_BASE_URL` / `ERP_API_KEY` | `InMemoryIdempotentErpAdapter` | Simula liquidação idempotente em memória por `execution_idempotency_key` (não movimenta dinheiro real). |
| `TELEGRAM_BOT_TOKEN` / `SLACK_BOT_TOKEN` | `_LogOnlyHitlNotifier` | Registra o alerta HITL nos logs estruturados (sem PII em claro) em vez de enviar mensagem externa. |

---

## Configuração Rápida de HITL (Telegram / Slack)

### Telegram
Defina no `.env`:
```env
TELEGRAM_BOT_TOKEN=<seu-bot-token>
TELEGRAM_CHAT_ID=<id-do-grupo-ou-usuario>
TELEGRAM_WEBHOOK_SECRET=<segredo-aleatorio>
```
Registre o webhook apontando para sua URL **HTTPS** pública (ex.: ngrok ou Cloud Run), filtrando apenas `callback_query`:
```bash
curl -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/setWebhook" \
  -H "Content-Type: application/json" \
  -d "{\"url\": \"https://<sua-url>/v1/webhooks/telegram\", \"secret_token\": \"${TELEGRAM_WEBHOOK_SECRET}\", \"allowed_updates\": [\"callback_query\"], \"drop_pending_updates\": true}"
```
> **Importante:** `"allowed_updates": ["callback_query"]` evita que comandos como `/start` ou mensagens de texto enviadas ao bot disparem loops de `400 Bad Request` no webhook. O campo `"drop_pending_updates": true` descarta eventuais updates antigos acumulados.

Ao clicar em **Aprovar** ou **Rejeitar**, o worker adquire o lock por `thread_id`, consome o token de uso único, retoma o grafo via `Command(resume=...)` e responde via `answerCallbackQuery` confirmando a decisão (ou informando que já foi registrada em cliques duplicados).

### Slack
Defina `SLACK_BOT_TOKEN`, `SLACK_CHANNEL_ID` e `SLACK_SIGNING_SECRET` no `.env` e aponte a Interactivity URL do app Slack para `POST /v1/webhooks/slack`.

---

## Exemplo de Ingestão Assinada (HMAC-SHA256)

O exemplo abaixo usa o mesmo segredo padrão de [`.env.example`](.env.example) (`change-me-hmac-secret`), extrai o digest de forma portátil entre macOS (LibreSSL) e Linux (OpenSSL 3) e gera datas válidas dinamicamente (evitando disparo do guardrail `GR-006` de vencimento no passado ou acima de 90 dias):

```bash
SECRET="${WEBHOOK_HMAC_SECRET:-change-me-hmac-secret}"
TS=$(date +%s)
ISSUE_DATE=$(python3 -c "from datetime import date; print(date.today().isoformat())")
DUE_DATE=$(python3 -c "from datetime import date, timedelta; print((date.today() + timedelta(days=10)).isoformat())")
BODY="{\"external_event_id\":\"evt-001\",\"vendor_id\":\"vendor-demo\",\"vendor_name\":\"Acme Cloud Services\",\"vendor_tax_id\":\"12.345.678/0001-90\",\"invoice_number\":\"INV-001\",\"cost_center\":\"CC-ENG\",\"category\":\"SAAS\",\"amount\":\"1500.00\",\"currency\":\"BRL\",\"issue_date\":\"${ISSUE_DATE}\",\"due_date\":\"${DUE_DATE}\",\"destination\":{\"method\":\"PIX\",\"pix_key\":\"billing@acmecloud.com\"},\"description\":\"recurring cloud software\"}"
SIG="sha256=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | awk '{print $NF}')"

curl -i -X POST http://localhost:8000/v1/webhooks/charges \
  -H "Content-Type: application/json" \
  -H "X-LedgerGuard-Timestamp: ${TS}" \
  -H "X-LedgerGuard-Signature: ${SIG}" \
  -H "Idempotency-Key: idem-001" \
  -d "$BODY"
```

> **Nota sobre vigência de políticas:** a cláusula de exemplo criada por `python -m app.cli seed-demo` tem vigência fixa (`effective_from` / `effective_to` em `2026`). Se `ISSUE_DATE` estiver fora desse intervalo, o RAG retorna 0 políticas vigentes e o fluxo cairá corretamente em `NEEDS_REVIEW` (*fail-closed*). Cadastre uma política vigente para a data desejada via `POST /v1/admin/policies` ou `python -m app.cli seed-file`.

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

## Observabilidade e Provedores (LLM / Embeddings)

- **Logs Estruturados (JSON):** sanitização automática de PII e propagação de `correlation_id` (`X-Correlation-ID`), `thread_id` e `payment_run_id`.
- **LLM:** implementação padrão via `ChatOpenAI` (`with_structured_output(..., method="json_schema", strict=True)`, `temperature=0`, timeout rígido), totalmente desacoplada pelo protocolo `RiskEvaluatorPort` em `app/domain/ports.py` — permitindo plugar qualquer outro provedor sem alterar o domínio nem o grafo.
- **Embeddings:** usa `OpenAIEmbeddingProvider` (`EMBEDDING_MODEL`, padrão `text-embedding-3-small`) quando `LLM_API_KEY` está definido, aceitando endpoints compatíveis com OpenAI via `EMBEDDING_BASE_URL` (ex.: Azure OpenAI, vLLM, LiteLLM, gateways internos). Sem chave, faz fallback para `DeterministicHashEmbeddingProvider`.
- **Checkpoints Seguros:** `AsyncPostgresSaver` configurado com allowlist explícita de `msgpack` (`app/graph/serde.py`).

---

## Troubleshooting

- **`401 Unauthorized` / `Invalid HMAC signature` ou timestamp expirado em `POST /v1/webhooks/charges`:**
  Verifique se `SECRET` usado para assinar coincide exatamente com `WEBHOOK_HMAC_SECRET` no `.env`, se o corpo enviado em `-d` é byte-a-byte idêntico ao usado no cálculo do HMAC (sem espaços/quebras extras), se o relógio do host está sincronizado (janela anti-replay máxima de `300s`) e se está usando `awk '{print $NF}'` na saída do `openssl`.
- **Telegram recusa `setWebhook` ou entra em loop de `400 Bad Request`:**
  O Telegram exige URL **HTTPS** pública válida (localmente use um túnel como `ngrok` ou `cloudflared`). Sempre inclua `"allowed_updates": ["callback_query"]` (e `"drop_pending_updates": true` para limpar fila antiga) no `setWebhook` e confira se `TELEGRAM_WEBHOOK_SECRET` bate com o header `X-Telegram-Bot-Api-Secret-Token`.
- **`409 Conflict` ao reenviar `POST /v1/webhooks/charges`:**
  A mesma `Idempotency-Key` foi reutilizada com um payload diferente (hash `payload_sha256` divergente). Reenvios idempotentes só retornam `202 Accepted` quando o payload é idêntico; para enviar uma nova cobrança (ou testar alterações de valor/data), gere uma nova `Idempotency-Key`.

---

## Documentação de Referência

- [`CONTRIBUTING.md`](CONTRIBUTING.md) — GitFlow enxuto, Conventional Commits, invariantes e checklist de PR.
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
