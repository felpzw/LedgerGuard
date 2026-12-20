from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from typing import Any, cast
from uuid import UUID

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.adapters.erp_adapter import ErpHttpAdapter, InMemoryIdempotentErpAdapter
from app.adapters.postgres_queue import PostgresTaskQueue
from app.adapters.postgres_repo import PostgresPaymentRepository
from app.adapters.slack_adapter import SlackHitlAdapter
from app.adapters.telegram_adapter import TelegramHitlAdapter
from app.cli import build_embedder
from app.config import Settings, get_settings
from app.domain.models import HumanDecision
from app.domain.ports import (
    AsyncJobRecord,
    ErpPaymentPort,
    HitlAlertPayload,
    HitlNotifierPort,
    RiskEvaluatorPort,
    TaskQueuePort,
)
from app.graph.builder import build_ledgerguard_graph
from app.graph.llm import FakeStructuredLLM, LangChainRiskEvaluator
from app.graph.nodes import GraphDependencies
from app.graph.runner import LedgerGuardRunner
from app.graph.serde import build_checkpoint_serde
from app.observability import configure_structured_logging
from app.rag.retriever import PgVectorPolicyRetriever

logger = logging.getLogger("ledgerguard.worker")


class _LogOnlyHitlNotifier:
    async def send_review_alert(self, alert: HitlAlertPayload) -> str:
        logger.warning(
            "HITL alert queued (no chat channel configured) run=%s reasons=%s",
            alert.payment_run_id,
            [r.value for r in alert.reasons],
        )
        return alert.action_token


async def process_job(job: AsyncJobRecord, runner: LedgerGuardRunner) -> None:
    if job.job_type == "PROCESS_CHARGE":
        payment_run_id = UUID(str(job.payload["payment_run_id"]))
        await runner.start_charge_flow(payment_run_id)
        return

    if job.job_type == "RESUME_HITL":
        token = str(job.payload["token"])
        decision = HumanDecision.model_validate(job.payload["decision"])
        await runner.resume_hitl_flow(token=token, decision=decision)
        return

    raise ValueError(f"Unsupported job_type: {job.job_type}")


async def run_worker_loop(
    *,
    queue: TaskQueuePort,
    runner: LedgerGuardRunner,
    stop_event: asyncio.Event,
    poll_interval_seconds: float = 0.5,
    batch_size: int = 10,
) -> None:
    while not stop_event.is_set():
        jobs = await queue.dequeue_batch(limit=batch_size)
        if not jobs:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll_interval_seconds)
            except TimeoutError:
                continue
            continue

        for job in jobs:
            try:
                await process_job(job, runner)
                await queue.ack(job.id)
            except Exception as exc:
                logger.exception("Failed processing job id=%s type=%s", job.id, job.job_type)
                await queue.nack(job.id, error=str(exc))


def _build_notifier(settings: Settings) -> HitlNotifierPort:
    if settings.telegram_bot_token and settings.telegram_chat_id:
        return TelegramHitlAdapter(
            bot_token=settings.telegram_bot_token,
            chat_id=settings.telegram_chat_id,
        )
    if settings.slack_bot_token and settings.slack_channel_id:
        return SlackHitlAdapter(
            bot_token=settings.slack_bot_token,
            channel_id=settings.slack_channel_id,
        )
    return _LogOnlyHitlNotifier()


def _build_erp(settings: Settings) -> ErpPaymentPort:
    if settings.erp_base_url and settings.erp_api_key:
        return ErpHttpAdapter(
            base_url=settings.erp_base_url,
            api_key=settings.erp_api_key,
            timeout_seconds=settings.erp_timeout_seconds,
        )
    return InMemoryIdempotentErpAdapter()


def _build_risk_evaluator(settings: Settings) -> RiskEvaluatorPort:
    if settings.llm_api_key:
        return LangChainRiskEvaluator(
            model=settings.llm_model,
            api_key=settings.llm_api_key,
            timeout_seconds=settings.llm_timeout_seconds,
        )
    return FakeStructuredLLM(
        error=RuntimeError("LLM_API_KEY not configured (fail-closed to NEEDS_REVIEW)")
    )


async def main() -> None:
    settings = get_settings()
    configure_structured_logging(settings.log_level)

    pool = AsyncConnectionPool(
        conninfo=settings.database_url,
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        open=False,
        kwargs={"autocommit": True, "row_factory": dict_row},
    )
    await pool.open(wait=True)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    try:
        checkpointer = AsyncPostgresSaver(
            cast(AsyncConnectionPool[AsyncConnection[dict[str, Any]]], pool),
            serde=build_checkpoint_serde(),
        )
        await checkpointer.setup()

        repo = PostgresPaymentRepository(pool)
        queue = PostgresTaskQueue(pool)
        embedder = build_embedder(settings)
        retriever = PgVectorPolicyRetriever(pool, embedder)
        deps = GraphDependencies(
            repo=repo,
            retriever=retriever,
            risk_evaluator=_build_risk_evaluator(settings),
            notifier=_build_notifier(settings),
            erp=_build_erp(settings),
            auto_approve_limit=settings.auto_approve_limit,
            bank_change_cooldown_days=settings.bank_change_cooldown_days,
            max_auto_approve_risk_score=settings.max_auto_approve_risk_score,
            min_auto_approve_confidence=settings.min_auto_approve_confidence,
            rag_min_similarity=settings.rag_min_similarity,
            rag_top_k=settings.rag_top_k,
            llm_timeout_seconds=settings.llm_timeout_seconds,
            hitl_token_ttl_seconds=settings.hitl_token_ttl_seconds,
        )
        graph = build_ledgerguard_graph(deps, checkpointer)
        runner = LedgerGuardRunner(repo=repo, graph=graph)
        logger.info("LedgerGuard async worker started")
        await run_worker_loop(
            queue=queue,
            runner=runner,
            stop_event=stop_event,
            poll_interval_seconds=settings.worker_poll_interval_seconds,
            batch_size=settings.worker_batch_size,
        )
    finally:
        await pool.close()
        logger.info("LedgerGuard async worker stopped cleanly")


if __name__ == "__main__":
    asyncio.run(main())
