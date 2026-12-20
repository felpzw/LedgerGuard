# LedgerGuard — Especificação do Agente Fin (LangGraph) e Diretrizes de Construção

Este documento especifica (1) a máquina de estados agêntica de execução (**Agente Fin** em LangGraph), (2) os protocolos de citação obrigatória, *fail-closed* e HITL, e (3) as regras obrigatórias para engenheiros e agentes de codificação que implementarem o repositório.

---

## 1. Arquitetura do Grafo LangGraph (`app/graph/`)

### 1.1 Estado do Grafo (`LedgerGuardState`)

```python
from __future__ import annotations

from typing import Literal, TypedDict
from app.domain.models import (
    AgentRiskAssessment,
    ChargeWebhookPayload,
    GuardrailEvaluation,
    HumanDecision,
    PaymentStatus,
    ReviewReasonCode,
)
from app.rag.schemas import PolicyChunk


class LedgerGuardState(TypedDict, total=False):
    # Identidade e correlação
    payment_run_id: str
    thread_id: str
    execution_idempotency_key: str

    # Entrada normalizada
    charge: ChargeWebhookPayload
    masked_summary: dict[str, str]

    # Resultados determinísticos pré-LLM
    guardrail_eval: GuardrailEvaluation
    force_review: bool

    # Contexto RAG
    retrieved_policies: list[PolicyChunk]
    rag_error: str | None

    # Avaliação do LLM
    risk_assessment: AgentRiskAssessment | None
    llm_error: str | None

    # Decisão do Gate Determinístico Pós-LLM
    fail_closed_reasons: list[ReviewReasonCode]
    routing_decision: Literal["REJECT", "AUTO_APPROVE", "NEEDS_REVIEW"]

    # HITL (separação efeito colateral vs pausa pura)
    hitl_action_token: str | None
    hitl_dispatched: bool
    human_decision: HumanDecision | None

    # Execução e estado terminal
    erp_transaction_id: str | None
    final_status: PaymentStatus
```

### 1.2 Topologia de Nós e Roteamento Condicional

```mermaid
stateDiagram-v2
    [*] --> run_deterministic_guardrails

    run_deterministic_guardrails --> finalize_audit: HARD_REJECT
    run_deterministic_guardrails --> retrieve_active_policies: PASS ou FORCE_REVIEW

    retrieve_active_policies --> dispatch_hitl_alert: Erro RAG ou 0 políticas vigentes
    retrieve_active_policies --> evaluate_policy_and_risk: Políticas vigentes recuperadas

    evaluate_policy_and_risk --> verify_citations_and_gate: Sempre (sucesso ou erro capturado)

    verify_citations_and_gate --> execute_payment: AUTO_APPROVE (todas as travas OK)
    verify_citations_and_gate --> dispatch_hitl_alert: NEEDS_REVIEW (qualquer trava ou fail-closed)

    dispatch_hitl_alert --> await_human_decision: Alerta enviado (idempotente)
    await_human_decision --> execute_payment: Command(resume=APPROVE)
    await_human_decision --> finalize_audit: Command(resume=REJECT)

    execute_payment --> finalize_audit: EXECUTED ou EXECUTION_FAILED
    finalize_audit --> [*]
```

---

## 2. Contrato Detalhado de Cada Nó

### Nó 1: `run_deterministic_guardrails`
- **Natureza:** 100% determinístico (Python puro + leitura do cadastro/histórico de fornecedor).
- **Ação:** Executa `GR-001` a `GR-006` e gera `masked_summary` via `app/domain/masking.py`.
- **Saída:**
  - Se `HARD_REJECT`: define `routing_decision = "REJECT"`, `final_status = REJECTED_BY_GUARDRAIL` e salta direto para `finalize_audit`.
  - Se `FORCE_REVIEW`: marca `force_review = True`, acumula os `ReviewReasonCode` em `fail_closed_reasons` e segue para `retrieve_active_policies` para enriquecer o alerta HITL com a cláusula aplicável (sem jamais permitir auto-aprovação).

### Nó 2: `retrieve_active_policies`
- **Natureza:** Consulta vetorial + filtro SQL temporal em `pgvector`.
- **Ação:** Busca `top_k = 5` cláusulas com `status = 'ACTIVE'` e vigência válida na data da cobrança.
- **Fail-Closed:**
  - Qualquer exceção (timeout de embedding, queda de banco) é capturada, registra `RAG_RETRIEVAL_ERROR` e roteia para `dispatch_hitl_alert`.
  - Retorno vazio ou abaixo de `min_similarity` registra `POLICY_NOT_FOUND_OR_EXPIRED` e roteia para `dispatch_hitl_alert`.

### Nó 3: `evaluate_policy_and_risk`
- **Natureza:** Único nó que chama o LLM (via LangChain `with_structured_output(AgentRiskAssessment, method="json_schema", strict=True)`).
- **Configuração obrigatória:**
  - `temperature = 0`
  - Timeout rígido de chamada (ex.: `15.0s`), máximo 1 retry de transporte.
  - Entrada contém **apenas** `masked_summary`, dados financeiros não-sensíveis e a lista fechada de `retrieved_policies` com seus respectivos `clause_id` e `version`.
- **System Prompt (Diretrizes Centrais):**
  - Você é o analista de risco e conformidade do **LedgerGuard**.
  - Avalie a cobrança exclusivamente à luz das cláusulas fornecidas no contexto.
  - É obrigatório citar ao menos um `clause_id` exato presente no contexto.
  - Em caso de ambiguidade, conflito entre políticas ou sinal de anomalia, retorne `recommended_action = "NEEDS_REVIEW"`.
- **Fail-Closed:** Qualquer `TimeoutError`, `ValidationError` ou exceção do provedor é capturada em `llm_error` (nunca derruba silenciosamente nem aprova) e segue para `verify_citations_and_gate`.

### Nó 4: `verify_citations_and_gate` (Trava Determinística Pós-LLM)
- **Natureza:** 100% determinístico. É o árbitro final de *fail-closed*.
- **Verificações obrigatórias (todas precisam passar para `AUTO_APPROVE`):**
  1. `force_review is False` (nenhum guardrail pré-LLM pediu revisão).
  2. `llm_error is None` e `risk_assessment is not None`.
  3. `risk_assessment.recommended_action == "AUTO_APPROVE"`.
  4. `risk_assessment.risk_score <= MAX_AUTO_APPROVE_RISK_SCORE` (padrão: `25`).
  5. `risk_assessment.confidence >= MIN_AUTO_APPROVE_CONFIDENCE` (padrão: `0.85`).
  6. **Verificação Estrita de Citações:** `len(risk_assessment.citations) >= 1` **E** todo `(policy_code, clause_id, version)` citado existe literalmente na lista `retrieved_policies` retornada no Nó 2. Se o LLM alucinar um `clause_id` inexistente ou omitir citações, adiciona `MISSING_OR_INVALID_CITATION`.
- **Saída:**
  - Se todas as 6 travas passarem: `routing_decision = "AUTO_APPROVE"`.
  - Caso contrário: `routing_decision = "NEEDS_REVIEW"`, grava evento de auditoria com os motivos exatos.

### Nó 5: `dispatch_hitl_alert` (Efeito Colateral Isolado e Idempotente)
- **Natureza:** I/O externo controlado.
- **Por que existe separado do `interrupt()`:** Ao retomar um grafo pausado com `Command(resume=...)`, o LangGraph reexecuta o nó do `interrupt()` desde a primeira linha. Colocar envio de Telegram/Slack dentro do nó do `interrupt()` causaria alertas duplicados.
- **Ação:**
  1. Verifica `if state.get("hitl_dispatched"): return {}` (idempotente).
  2. Gera e persiste um `hitl_action_token` opaco no PostgreSQL vinculado ao `thread_id`.
  3. Atualiza `payment_runs.status = 'NEEDS_REVIEW'`.
  4. Envia mensagem ao Telegram/Slack contendo:
     - Valor, fornecedor, centro de custo e vencimento.
     - Dados bancários/Pix e CPF/CNPJ **obrigatoriamente mascarados**.
     - Motivos (`fail_closed_reasons`), `risk_score` e `clause_id` citados (se houver).
     - Dois botões interativos: `Aprovar` (`act:approve:<token>`) e `Rejeitar` (`act:reject:<token>`).
  5. Retorna `{"hitl_dispatched": True, "hitl_action_token": token}`.

### Nó 6: `await_human_decision` (Nó HITL Estritamente Puro)
- **Natureza:** **100% PURO.** Proibido qualquer chamada de rede, escrita em banco, log com efeito colateral ou geração de UUID/timestamp não determinístico antes do `interrupt()`.
- **Implementação de Referência:**

```python
from langgraph.types import interrupt
from app.domain.models import HumanDecision
from app.graph.state import LedgerGuardState


def await_human_decision(state: LedgerGuardState) -> dict[str, object]:
    resume_payload = interrupt(
        {
            "payment_run_id": state["payment_run_id"],
            "thread_id": state["thread_id"],
            "reasons": [r.value for r in state.get("fail_closed_reasons", [])],
        }
    )
    decision = HumanDecision.model_validate(resume_payload)
    next_status = (
        PaymentStatus.APPROVED_BY_HUMAN
        if decision.action == "APPROVE"
        else PaymentStatus.REJECTED_BY_HUMAN
    )
    return {
        "human_decision": decision,
        "final_status": next_status,
    }
```

### Nó 7: `execute_payment`
- **Natureza:** Efeito colateral idempotente contra `ErpPaymentPort`.
- **Ação:** Chama `erp_adapter.execute_payment(idempotency_key=state["execution_idempotency_key"], charge=state["charge"])`.
- **Garantia:** O ERP adapter usa `execution_idempotency_key` no header `Idempotency-Key` e persiste o recibo (`erp_transaction_id`). Se já tiver sido liquidado anteriormente, retorna o recibo existente sem reenviar pagamento.

### Nó 8: `finalize_audit`
- **Natureza:** Persistência transacional do estado terminal em `payment_runs` e registro final imutável em `audit_events` com snapshot completo (guardrails, chunks consultados, citações, decisão humana e recibo ERP).

---

## 3. Matriz de Testes e Avaliações Determinísticas (`tests/`)

Todo PR ou entrega de código deve passar integralmente na suíte Pytest abaixo (sem depender de chamadas reais de LLM nos testes determinísticos — usar `FakeStructuredLLM` injetado via DI):

| Camada | Caminho | Cenários Obrigatórios de Regressão |
|---|---|---|
| **Unit** | `tests/unit/test_guardrails.py` | Duplicidade (`HARD_REJECT`), fornecedor bloqueado (`HARD_REJECT`), troca de chave Pix (`FORCE_REVIEW`), valor acima da alçada (`FORCE_REVIEW`), mascaramento de CPF/CNPJ/Pix/IBAN. |
| **Unit** | `tests/unit/test_citation_gate.py` | Citação válida (`AUTO_APPROVE`), citação alucinada fora dos chunks (`NEEDS_REVIEW`), lista vazia de citações (`NEEDS_REVIEW`), `FORCE_REVIEW` + LLM tentando aprovar (deve permanecer `NEEDS_REVIEW`). |
| **Integration** | `tests/integration/test_webhook_hmac.py` | Assinatura válida retorna `202` em menos de 200ms; assinatura inválida retorna `401`; timestamp expirado retorna `401`; mesma `Idempotency-Key` + mesmo payload retorna `202` sem duplicar job; payload diferente retorna `409`. |
| **Integration** | `tests/integration/test_hitl_resume_lock.py` | Pausa em `interrupt()`, checkpoint salvo no `AsyncPostgresSaver`, 2 retomadas simultâneas via `Command(resume=...)` para o mesmo `thread_id` resultam em **exatamente 1** execução no ERP. |
| **Regression** | `tests/regression/test_fail_closed_suite.py` | (1) Política expirada no `pgvector` -> `NEEDS_REVIEW`; (2) Timeout de LLM -> `NEEDS_REVIEW`; (3) JSON malformado do LLM -> `NEEDS_REVIEW`; (4) Queda do `pgvector` -> `NEEDS_REVIEW`; (5) Troca de chave Pix -> nunca auto-aprova; (6) Acima da alçada -> nunca auto-aprova. |

---

## 4. Regras para Agentes de Codificação (Coding Agent Guardrails)

Ao gerar ou modificar código no repositório **LedgerGuard**, siga rigorosamente:

1. **Tipagem Estrita:** Python 3.12, `from __future__ import annotations`, tipagem completa compatível com `mypy --strict` / `ruff`. Proibido `Any` injustificado em `app/domain/`.
2. **Fronteiras Pydantic v2:** Nunca passe `dict` cru entre API, domínio, RAG e adapters. Use os modelos de `app/domain/models.py`.
3. **Sem Dinheiro em `float`:** Valores monetários sempre em `Decimal` (domínio) ou `int` em centavos (banco/ERP).
4. **Proibição de Efeito Colateral no `interrupt()`:** Jamais importe clientes HTTP, adapters de Telegram/Slack ou repositórios de escrita dentro de `await_human_decision`.
5. **Isolamento de Dependências:** `app/domain/` **não pode importar** `fastapi`, `langgraph`, `langchain`, `psycopg` ou SDKs de mensageria. Toda dependência externa entra via `Protocol` definido em `app/domain/ports.py`.
6. **Segurança em Mensagens de Chat:** Qualquer texto enviado por `telegram_adapter.py` ou `slack_adapter.py` deve passar obrigatoriamente por `mask_sensitive_fields()` antes do envio, com teste unitário garantindo que CPF, CNPJ, chave Pix e IBAN originais não apareçam na string final.
7. **Sem Auto-Aprovação por Fallback:** Em qualquer bloco `except`, o único destino permitido para decisão de pagamento é `NEEDS_REVIEW` (ou `EXECUTION_FAILED` na etapa pós-aprovação do ERP).
