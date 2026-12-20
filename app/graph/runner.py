from __future__ import annotations

from typing import Any
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict

from app.domain.enums import PaymentStatus
from app.domain.models import HumanDecision
from app.domain.ports import PaymentRepositoryPort
from app.graph.state import LedgerGuardState


class RunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    payment_run_id: str
    thread_id: str
    final_status: PaymentStatus
    interrupted: bool
    already_processed: bool = False
    erp_transaction_id: str | None = None
    hitl_action_token: str | None = None


class LedgerGuardRunner:
    """Executes and resumes the LangGraph Fin Agent with thread_id advisory locking."""

    def __init__(
        self,
        *,
        repo: PaymentRepositoryPort,
        graph: CompiledStateGraph[Any, Any, Any, Any],
    ) -> None:
        self._repo = repo
        self._graph = graph

    async def start_charge_flow(self, payment_run_id: UUID) -> RunResult:
        run = await self._repo.get_payment_run(payment_run_id)
        if run is None:
            raise ValueError(f"Payment run not found: {payment_run_id}")

        initial_state: LedgerGuardState = {
            "payment_run_id": str(run.id),
            "thread_id": run.thread_id,
            "execution_idempotency_key": run.execution_idempotency_key,
            "charge": run.payload,
            "fail_closed_reasons": [],
            "hitl_dispatched": False,
        }
        config: RunnableConfig = {"configurable": {"thread_id": run.thread_id}}

        async with self._repo.acquire_thread_lock(run.thread_id):
            result_state: dict[str, Any] = await self._graph.ainvoke(initial_state, config=config)

        interrupted = "__interrupt__" in result_state
        default_status = PaymentStatus.NEEDS_REVIEW if interrupted else run.status
        status = PaymentStatus(result_state.get("final_status", default_status))
        return RunResult(
            payment_run_id=str(run.id),
            thread_id=run.thread_id,
            final_status=status,
            interrupted=interrupted,
            erp_transaction_id=result_state.get("erp_transaction_id"),
            hitl_action_token=result_state.get("hitl_action_token"),
        )

    async def resume_hitl_flow(
        self,
        *,
        token: str,
        decision: HumanDecision,
    ) -> RunResult:
        token_record = await self._repo.get_hitl_token(token)
        if token_record is None:
            raise ValueError("HITL action token not found")

        thread_id = token_record.thread_id
        payment_run_id = token_record.payment_run_id

        async with self._repo.acquire_thread_lock(thread_id):
            consumed = await self._repo.consume_hitl_token(
                token=token,
                action=decision.action,
                consumed_by=f"{decision.reviewer_channel}:{decision.reviewer_id}",
            )
            if consumed is None:
                existing = await self._repo.get_payment_run(payment_run_id)
                return RunResult(
                    payment_run_id=str(payment_run_id),
                    thread_id=thread_id,
                    final_status=existing.status if existing else PaymentStatus.NEEDS_REVIEW,
                    interrupted=False,
                    already_processed=True,
                    erp_transaction_id=existing.erp_transaction_id if existing else None,
                )

            run = await self._repo.get_payment_run(payment_run_id)
            if run is None or run.status != PaymentStatus.NEEDS_REVIEW:
                return RunResult(
                    payment_run_id=str(payment_run_id),
                    thread_id=thread_id,
                    final_status=run.status if run else PaymentStatus.NEEDS_REVIEW,
                    interrupted=False,
                    already_processed=True,
                    erp_transaction_id=run.erp_transaction_id if run else None,
                )

            config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
            resume_cmd: Command[Any] = Command(resume=decision.model_dump(mode="json"))
            result_state: dict[str, Any] = await self._graph.ainvoke(resume_cmd, config=config)

        interrupted = "__interrupt__" in result_state
        final_status = PaymentStatus(result_state.get("final_status", PaymentStatus.NEEDS_REVIEW))
        return RunResult(
            payment_run_id=str(payment_run_id),
            thread_id=thread_id,
            final_status=final_status,
            interrupted=interrupted,
            already_processed=False,
            erp_transaction_id=result_state.get("erp_transaction_id"),
            hitl_action_token=token,
        )
