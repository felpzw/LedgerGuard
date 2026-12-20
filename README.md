# LedgerGuard

**Agente Fin — Triagem e Controle de Auto-Pagamento (*Fail-Closed*)**

Sistema híbrido (determinístico + agêntico) em Python 3.12, FastAPI, LangGraph e PostgreSQL 16 + `pgvector` para triagem de cobranças, verificação de políticas financeiras vigentes com citação obrigatória, aprovação humana (HITL via Telegram/Slack) e liquidação idempotente com trilha de auditoria imutável.

## Documentação de Referência
- [`ARCHITECTURE.md`](ARCHITECTURE.md) — Topologia, concorrência, persistência e segurança.
- [`DOMAIN.md`](DOMAIN.md) — Enums, modelos Pydantic v2, guardrails `GR-001`..`GR-006` e mascaramento de PII.
- [`AGENTS.md`](AGENTS.md) — Máquina de estados LangGraph, protocolo de citações e diretrizes de implementação.

## Quickstart Local

### 1. Configurar variáveis de ambiente
```bash
cp .env.example .env
```

### 2. Subir PostgreSQL + `pgvector` e serviços
```bash
docker compose up -d postgres
```

### 3. Instalar dependências (Python 3.12)
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 4. Executar migrações do banco (Alembic)
```bash
alembic upgrade head
```

### 5. Popular políticas e fornecedor de exemplo (CLI)
```bash
python -m app.cli seed-demo
```

### 6. Executar API e Worker
```bash
# Terminal 1 — API FastAPI
uvicorn app.main:app --reload --port 8000

# Terminal 2 — Worker LangGraph assíncrono
python -m app.workers.main
```

## Endpoints Principais
| Método | Rota | Descrição |
|---|---|---|
| `GET` | `/healthz` | Liveness probe |
| `GET` | `/readyz` | Readiness probe (PostgreSQL + `pgvector`) |
| `POST` | `/v1/webhooks/charges` | Ingestão HMAC-SHA256 + anti-replay 300s (`202 Accepted`) |
| `POST` | `/v1/webhooks/telegram` | Callback interativo Telegram (`RESUME_HITL`) |
| `POST` | `/v1/webhooks/slack` | Callback interativo Slack Block Kit (`RESUME_HITL`) |
| `POST` | `/v1/admin/vendors` | Cadastro/atualização de fornecedor (`X-Admin-Api-Key`) |
| `POST` | `/v1/admin/policies` | Ingestão versionada de políticas no `pgvector` (`X-Admin-Api-Key`) |

## Quality Gates
```bash
ruff check .
mypy --strict app
pytest -q
```
