from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from app.domain.models import AgentRiskAssessment
from app.domain.ports import PolicyChunkDTO

SYSTEM_PROMPT = """Você é o analista de risco e conformidade do LedgerGuard.
Avalie a cobrança exclusivamente à luz das cláusulas de política fornecidas no contexto.
Regras obrigatórias:
1. Cite ao menos um (policy_code, clause_id, version) exato presente no contexto.
2. Nunca invente cláusulas nem cite políticas ausentes do contexto.
3. Em caso de ambiguidade, conflito entre políticas ou sinal de anomalia,
   retorne recommended_action = "NEEDS_REVIEW".
4. Não inclua dados pessoais sensíveis (CPF, CNPJ, chave Pix, IBAN) na justificativa.
"""


class LangChainRiskEvaluator:
    """Production LLM risk evaluator with strict JSON schema output and hard timeout."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        timeout_seconds: float = 15.0,
        max_retries: int = 1,
    ) -> None:
        self._timeout_seconds = timeout_seconds
        base_llm = ChatOpenAI(
            model=model,
            api_key=SecretStr(api_key),
            temperature=0,
            timeout=timeout_seconds,
            max_retries=max_retries,
        )
        self._structured_llm = base_llm.with_structured_output(
            AgentRiskAssessment,
            method="json_schema",
            strict=True,
        )

    async def evaluate(
        self,
        *,
        masked_summary: dict[str, str],
        policies: Sequence[PolicyChunkDTO],
    ) -> AgentRiskAssessment:
        policy_context = [
            {
                "policy_code": p.policy_code,
                "clause_id": p.clause_id,
                "version": p.version,
                "effective_from": p.effective_from.isoformat(),
                "effective_to": p.effective_to.isoformat() if p.effective_to else None,
                "content": p.content,
            }
            for p in policies
        ]
        user_payload = json.dumps(
            {
                "charge_summary_masked": masked_summary,
                "active_policy_clauses": policy_context,
            },
            ensure_ascii=False,
        )
        messages = [
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=user_payload),
        ]
        result = await asyncio.wait_for(
            self._structured_llm.ainvoke(messages),
            timeout=self._timeout_seconds,
        )
        return AgentRiskAssessment.model_validate(result)


class FakeStructuredLLM:
    """Deterministic test double for RiskEvaluatorPort — zero network calls."""

    def __init__(
        self,
        *,
        response: AgentRiskAssessment | None = None,
        handler: Callable[[dict[str, str], Sequence[PolicyChunkDTO]], AgentRiskAssessment]
        | None = None,
        error: Exception | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self._response = response
        self._handler = handler
        self._error = error
        self._delay_seconds = delay_seconds
        self.call_count: int = 0
        self.last_masked_summary: dict[str, str] | None = None
        self.last_policies: list[PolicyChunkDTO] = []

    async def evaluate(
        self,
        *,
        masked_summary: dict[str, str],
        policies: Sequence[PolicyChunkDTO],
    ) -> AgentRiskAssessment:
        self.call_count += 1
        self.last_masked_summary = dict(masked_summary)
        self.last_policies = list(policies)

        if self._delay_seconds > 0:
            await asyncio.sleep(self._delay_seconds)
        if self._error is not None:
            raise self._error
        if self._handler is not None:
            return self._handler(masked_summary, policies)
        if self._response is not None:
            return self._response
        raise ValueError("FakeStructuredLLM has no configured response or handler")
