# LedgerGuard — Modelo de Domínio e Regras de Negócio

Este documento define a linguagem ubíqua, os contratos Pydantic v2, os guardrails determinísticos, as regras de mascaramento de PII e os critérios de vigência de políticas do **LedgerGuard**.

---

## 1. Linguagem Ubíqua e Máquina de Estados de Negócio

| Estado (`PaymentStatus`) | Significado | Terminal? |
|---|---|---|
| `RECEIVED` | Cobrança validada via HMAC e persistida para triagem | Não |
| `REJECTED_BY_GUARDRAIL` | Bloqueada por regra determinística pré-LLM (ex.: duplicidade, fornecedor bloqueado) | Sim |
| `AUTO_APPROVED` | Aprovada automaticamente após guardrails + RAG vigente + citação válida + risco baixo | Não (segue para ERP) |
| `NEEDS_REVIEW` | Pausada para decisão humana (HITL) — inclui qualquer fallback *fail-closed* | Não (aguarda resume) |
| `APPROVED_BY_HUMAN` | Aprovada por operador autorizado via Telegram/Slack | Não (segue para ERP) |
| `REJECTED_BY_HUMAN` | Rejeitada por operador autorizado via Telegram/Slack | Sim |
| `EXECUTED` | Liquidação confirmada pelo ERP com `execution_idempotency_key` | Sim |
| `EXECUTION_FAILED` | Falha definitiva na liquidação pelo ERP; requer tratamento operacional | Sim |

---

## 2. Contratos de Fronteira (Pydantic v2 — Strict Mode)

Todos os dados que cruzam API, banco, RAG, LLM e adapters devem ser validados com **Pydantic v2** (`ConfigDict(extra="forbid", frozen=True)` onde aplicável). Valores monetários usam **inteiros em centavos (`int`)** ou **`Decimal` quantizado** — nunca `float`.

```python
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PaymentStatus(StrEnum):
    RECEIVED = "RECEIVED"
    REJECTED_BY_GUARDRAIL = "REJECTED_BY_GUARDRAIL"
    AUTO_APPROVED = "AUTO_APPROVED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    APPROVED_BY_HUMAN = "APPROVED_BY_HUMAN"
    REJECTED_BY_HUMAN = "REJECTED_BY_HUMAN"
    EXECUTED = "EXECUTED"
    EXECUTION_FAILED = "EXECUTION_FAILED"


class GuardrailOutcome(StrEnum):
    PASS = "PASS"
    FORCE_REVIEW = "FORCE_REVIEW"
    HARD_REJECT = "HARD_REJECT"


class ReviewReasonCode(StrEnum):
    AMOUNT_ABOVE_AUTO_LIMIT = "AMOUNT_ABOVE_AUTO_LIMIT"
    PIX_OR_BANK_CHANGE_DETECTED = "PIX_OR_BANK_CHANGE_DETECTED"
    POLICY_NOT_FOUND_OR_EXPIRED = "POLICY_NOT_FOUND_OR_EXPIRED"
    MISSING_OR_INVALID_CITATION = "MISSING_OR_INVALID_CITATION"
    RISK_ANOMALY_FLAGGED = "RISK_ANOMALY_FLAGGED"
    LLM_TIMEOUT_OR_SCHEMA_ERROR = "LLM_TIMEOUT_OR_SCHEMA_ERROR"
    RAG_RETRIEVAL_ERROR = "RAG_RETRIEVAL_ERROR"
    LOW_CONFIDENCE_DECISION = "LOW_CONFIDENCE_DECISION"


class GuardrailRejectCode(StrEnum):
    DUPLICATE_INVOICE = "DUPLICATE_INVOICE"
    VENDOR_BLOCKED_OR_INACTIVE = "VENDOR_BLOCKED_OR_INACTIVE"
    INVALID_AMOUNT_OR_CURRENCY = "INVALID_AMOUNT_OR_CURRENCY"
    PAST_DUE_BEYOND_LIMIT = "PAST_DUE_BEYOND_LIMIT"


class PaymentDestination(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    method: Literal["PIX", "TED", "IBAN"]
    pix_key: str | None = None
    iban: str | None = None
    bank_code: str | None = None
    branch: str | None = None
    account_number: str | None = None


class ChargeWebhookPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    external_event_id: str = Field(min_length=4, max_length=128)
    vendor_id: str = Field(min_length=2, max_length=64)
    vendor_name: str = Field(min_length=2, max_length=200)
    vendor_tax_id: str = Field(description="CPF ou CNPJ sem formatação ou formatado")
    invoice_number: str = Field(min_length=1, max_length=64)
    cost_center: str = Field(min_length=2, max_length=64)
    category: str = Field(min_length=2, max_length=64)
    amount: Decimal = Field(gt=Decimal("0"))
    currency: Literal["BRL", "USD", "EUR"] = "BRL"
    issue_date: date
    due_date: date
    destination: PaymentDestination
    description: str = Field(default="", max_length=500)

    @field_validator("amount")
    @classmethod
    def validate_two_decimal_places(cls, v: Decimal) -> Decimal:
        if v.as_tuple().exponent < -2:
            raise ValueError("amount must have at most 2 decimal places")
        return v


class GuardrailFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    rule_id: str
    outcome: GuardrailOutcome
    code: GuardrailRejectCode | ReviewReasonCode
    message: str


class GuardrailEvaluation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    overall_outcome: GuardrailOutcome
    findings: list[GuardrailFinding] = Field(default_factory=list)


class PolicyCitation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_code: str
    clause_id: str
    version: str
    excerpt: str = Field(min_length=10, max_length=400)


class AgentRiskAssessment(BaseModel):
    """Contrato estrito de saída estruturada do LLM."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    recommended_action: Literal["AUTO_APPROVE", "NEEDS_REVIEW"]
    risk_score: int = Field(ge=0, le=100)
    confidence: float = Field(ge=0.0, le=1.0)
    citations: list[PolicyCitation] = Field(min_length=1)
    anomaly_flags: list[str] = Field(default_factory=list)
    rationale: str = Field(min_length=20, max_length=1000)


class HumanDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Literal["APPROVE", "REJECT"]
    reviewer_id: str
    reviewer_channel: Literal["TELEGRAM", "SLACK"]
    reviewer_name: str
    comment: str | None = None
    decided_at: datetime


class AuditEventRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    payment_run_id: UUID
    thread_id: str
    event_type: str
    actor_type: Literal["SYSTEM", "GUARDRAIL", "AGENT", "HUMAN", "ERP"]
    actor_id: str
    decision_snapshot: dict[str, object]
```

---

## 3. Catálogo de Guardrails Determinísticos (Pré-LLM)

Executados em `app/domain/guardrails.py` **antes** de qualquer chamada vetorial ou de LLM. São 100% puros e testáveis unitariamente.

| ID | Regra | Condição de Disparo | Resultado | Pode ser sobrescrito pelo LLM? |
|---|---|---|---|---|
| `GR-001` | **Duplicidade de Fatura** | `(vendor_id, invoice_number)` já existe com status diferente de `REJECTED_*` | `HARD_REJECT` (`DUPLICATE_INVOICE`) | **Nunca** |
| `GR-002` | **Fornecedor Inativo / Bloqueado** | `vendor.status != "ACTIVE"` ou presente em *denylist* | `HARD_REJECT` (`VENDOR_BLOCKED_OR_INACTIVE`) | **Nunca** |
| `GR-003` | **Sanidade Monetária** | `amount <= 0` ou moeda não autorizada para auto-pagamento | `HARD_REJECT` (`INVALID_AMOUNT_OR_CURRENCY`) | **Nunca** |
| `GR-004` | **Troca de Chave Pix / Conta Bancária** | `destination` diverge da conta homologada atual do fornecedor ou foi alterada nos últimos N dias (padrão: 7 dias) | `FORCE_REVIEW` (`PIX_OR_BANK_CHANGE_DETECTED`) | **Nunca** |
| `GR-005` | **Alçada de Auto-Pagamento** | `amount > auto_approve_limit` (padrão configurável, ex.: `R$ 5.000,00` ou limite específico da categoria) | `FORCE_REVIEW` (`AMOUNT_ABOVE_AUTO_LIMIT`) | **Nunca** |
| `GR-006` | **Janela de Vencimento Anômala** | `due_date < today` (vencida além da tolerância) ou `due_date > today + 90d` | `FORCE_REVIEW` (`RISK_ANOMALY_FLAGGED`) | **Nunca** |

**Regra de Precedência:**
`HARD_REJECT` prevalece sobre `FORCE_REVIEW`, que prevalece sobre `PASS`. Se qualquer regra retornar `FORCE_REVIEW`, a decisão final do pipeline **jamais** poderá ser `AUTO_APPROVED`, mesmo que o LLM recomende aprovação.

---

## 4. Regras de Vigência de Políticas (RAG)

Políticas financeiras têm validade temporal estrita. O sistema nunca deve fundamentar uma decisão em política revogada, futura ou expirada.

### Metadados Obrigatórios por Chunk (`policy_chunks`)
- `policy_code`: identificador da política (ex.: `POL-FIN-001`).
- `clause_id`: identificador único da cláusula (ex.: `POL-FIN-001#CL-4.2`).
- `version`: versão semântica (ex.: `2026.1`).
- `status`: `ACTIVE`, `SUPERSEDED` ou `REVOKED`.
- `effective_from` (`DATE`) e `effective_to` (`DATE | NULL`).
- `applies_to_categories` / `cost_centers`: escopo opcional para filtragem híbrida.

### Filtro Temporal Obrigatório na Query SQL (`pgvector`)
Para uma cobrança com data de referência `ref_date` (data de processamento `CURRENT_DATE` ou `issue_date`, conforme regra contábil configurada):

```sql
WHERE status = 'ACTIVE'
  AND effective_from <= :ref_date
  AND (effective_to IS NULL OR effective_to >= :ref_date)
```

Se a busca retornar **0 chunks vigentes** ou similaridade abaixo do piso mínimo (`min_similarity`, padrão `0.65`), o nó de RAG marca `fail_closed_reason = POLICY_NOT_FOUND_OR_EXPIRED` e o grafo desvia obrigatoriamente para `NEEDS_REVIEW`.

---

## 5. Política de Mascaramento de Dados Sensíveis (PII)

Implementada em `app/domain/masking.py` e aplicada obrigatoriamente antes de:
1. Enviar mensagens ao Telegram ou Slack.
2. Gravar logs estruturados.
3. Montar prompts enviados a provedores externos de LLM.

| Tipo de Dado | Exemplo Original | Saída Mascarada | Regra |
|---|---|---|---|
| **CPF** | `123.456.789-01` | `***.456.789-**` | Preserva apenas 6 dígitos centrais |
| **CNPJ** | `12.345.678/0001-90` | `**.345.678/0001-**` | Preserva núcleo + filial, oculta extremos |
| **Pix (E-mail)** | `financeiro@empresa.com.br` | `fi***@empresa.com.br` | Preserva 2 primeiros chars + domínio |
| **Pix (Telefone)** | `+5544999887766` | `+55*******7766` | Preserva DDI + 4 dígitos finais |
| **Pix (EVP / Aleatória)** | `a1b2c3d4-e5f6-7890-abcd-ef1234567890` | `a1b2****-****-****-****-********7890` | Preserva 4 iniciais e 4 finais |
| **IBAN / Conta** | `BR1800360305000010009795493P1` | `BR18*********************93P1` | Preserva país/dígito + 4 finais |
