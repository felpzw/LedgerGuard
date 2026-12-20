from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.adapters.slack_adapter import SlackHitlAdapter
from app.adapters.telegram_adapter import TelegramHitlAdapter
from app.domain.enums import PaymentStatus
from app.domain.models import HumanDecision
from app.domain.ports import AsyncJobRecord
from app.graph.runner import RunResult
from app.workers.main import format_hitl_feedback_message, process_job


class _StubRunner:
    def __init__(self, *, already_processed: bool, status: PaymentStatus) -> None:
        self._result = RunResult(
            payment_run_id=str(uuid4()),
            thread_id="charge-test",
            final_status=status,
            interrupted=False,
            already_processed=already_processed,
        )

    async def start_charge_flow(self, payment_run_id: object) -> RunResult:
        return self._result

    async def resume_hitl_flow(self, *, token: str, decision: HumanDecision) -> RunResult:
        return self._result


def test_format_hitl_feedback_message_first_and_duplicate() -> None:
    decision = HumanDecision(
        action="APPROVE",
        reviewer_id="u1",
        reviewer_channel="TELEGRAM",
        reviewer_name="CFO",
        decided_at=datetime(2026, 12, 20, tzinfo=UTC),
    )
    first = format_hitl_feedback_message(
        RunResult(
            payment_run_id="r1",
            thread_id="t1",
            final_status=PaymentStatus.EXECUTED,
            interrupted=False,
            already_processed=False,
        ),
        decision,
    )
    dup = format_hitl_feedback_message(
        RunResult(
            payment_run_id="r1",
            thread_id="t1",
            final_status=PaymentStatus.EXECUTED,
            interrupted=False,
            already_processed=True,
        ),
        decision,
    )
    assert "Decisão registrada" in first
    assert "CFO" in first
    assert "já registrada" in dup


async def test_telegram_and_slack_feedback_dispatch_in_worker() -> None:
    tg_calls: list[dict[str, object]] = []
    slack_calls: list[dict[str, object]] = []

    def tg_handler(req: httpx.Request) -> httpx.Response:
        tg_calls.append({"url": str(req.url), "body": json.loads(req.content)})
        return httpx.Response(200, json={"ok": True})

    def slack_handler(req: httpx.Request) -> httpx.Response:
        slack_calls.append({"url": str(req.url), "body": json.loads(req.content)})
        return httpx.Response(200, text="ok")

    decision_dict: dict[str, object] = {
        "action": "APPROVE",
        "reviewer_id": "42",
        "reviewer_channel": "TELEGRAM",
        "reviewer_name": "cfo",
        "decided_at": "2026-12-20T12:00:00Z",
    }

    async with httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_client:
        tg_adapter = TelegramHitlAdapter(bot_token="tok", chat_id="1", client=tg_client)
        tg_job = AsyncJobRecord(
            id=uuid4(),
            job_type="RESUME_HITL",
            payload={
                "token": "tok-abc12345",
                "callback_query_id": "cbq-999",
                "decision": decision_dict,
            },
            status="PROCESSING",
            attempts=1,
            max_attempts=5,
            available_at=datetime.now(tz=UTC),
        )
        await process_job(
            tg_job,
            _StubRunner(already_processed=False, status=PaymentStatus.EXECUTED),  # type: ignore[arg-type]
            notifier=tg_adapter,
        )

    assert len(tg_calls) == 1
    assert str(tg_calls[0]["url"]).endswith("/answerCallbackQuery")
    assert tg_calls[0]["body"]["callback_query_id"] == "cbq-999"  # type: ignore[index]

    async with httpx.AsyncClient(transport=httpx.MockTransport(slack_handler)) as slack_client:
        slack_adapter = SlackHitlAdapter(bot_token="xoxb", channel_id="C1", client=slack_client)
        slack_job = AsyncJobRecord(
            id=uuid4(),
            job_type="RESUME_HITL",
            payload={
                "token": "tok-abc12345",
                "response_url": "https://hooks.slack.com/actions/T1/B1/X1",
                "decision": {**decision_dict, "reviewer_channel": "SLACK"},
            },
            status="PROCESSING",
            attempts=1,
            max_attempts=5,
            available_at=datetime.now(tz=UTC),
        )
        await process_job(
            slack_job,
            _StubRunner(already_processed=True, status=PaymentStatus.EXECUTED),  # type: ignore[arg-type]
            notifier=slack_adapter,
        )

    assert len(slack_calls) == 1
    assert slack_calls[0]["url"] == "https://hooks.slack.com/actions/T1/B1/X1"
    assert "já registrada" in slack_calls[0]["body"]["text"]  # type: ignore[index]


def test_alembic_revision_chain_is_valid() -> None:
    ini_path = Path(__file__).resolve().parents[2] / "alembic.ini"
    cfg = Config(str(ini_path))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_heads() == ["0001_initial_schema"]
