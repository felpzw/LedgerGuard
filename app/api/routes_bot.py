from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from datetime import UTC, datetime
from urllib.parse import parse_qs

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict

from app.config import Settings
from app.domain.ports import TaskQueuePort

router = APIRouter(prefix="/v1/webhooks", tags=["bot-webhooks"])

_ACTION_DATA_RE = re.compile(r"^act:(approve|reject):([A-Za-z0-9_-]{8,32})$")


class BotCallbackAck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str = "queued"
    job_id: str


def _parse_action_data(raw_data: str) -> tuple[str, str]:
    match = _ACTION_DATA_RE.match(raw_data.strip())
    if not match:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid callback action payload",
        )
    action = "APPROVE" if match.group(1) == "approve" else "REJECT"
    return action, match.group(2)


def _verify_slack_signature(
    *,
    signing_secret: str,
    timestamp: str | None,
    signature: str | None,
    raw_body: bytes,
    max_skew_seconds: int = 300,
) -> None:
    if not timestamp or not signature:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Slack signature headers",
        )
    try:
        ts_int = int(timestamp)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed Slack timestamp",
        ) from exc
    if abs(int(time.time()) - ts_int) > max_skew_seconds:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Expired Slack timestamp",
        )
    basestring = f"v0:{timestamp}:".encode() + raw_body
    digest = hmac.new(signing_secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
    expected = f"v0={digest}"
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Slack signature",
        )


@router.post("/telegram", response_model=BotCallbackAck, status_code=status.HTTP_202_ACCEPTED)
async def telegram_callback(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> BotCallbackAck:
    settings: Settings = request.app.state.settings
    if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
        settings.telegram_webhook_secret, x_telegram_bot_api_secret_token
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Telegram webhook secret token",
        )

    queue: TaskQueuePort | None = getattr(request.app.state, "task_queue", None)
    if queue is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Task queue not configured",
        )

    body = await request.json()
    callback_query = body.get("callback_query")
    if not isinstance(callback_query, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing callback_query",
        )

    data = str(callback_query.get("data", ""))
    action, token = _parse_action_data(data)
    callback_query_id = (
        str(callback_query["id"]) if callback_query.get("id") is not None else None
    )
    user = callback_query.get("from") or {}
    reviewer_id = str(user.get("id", "unknown"))
    reviewer_name = str(user.get("username") or user.get("first_name") or reviewer_id)

    job_payload: dict[str, object] = {
        "token": token,
        "decision": {
            "action": action,
            "reviewer_id": reviewer_id,
            "reviewer_channel": "TELEGRAM",
            "reviewer_name": reviewer_name,
            "comment": None,
            "decided_at": datetime.now(tz=UTC).isoformat(),
        },
    }
    if callback_query_id:
        job_payload["callback_query_id"] = callback_query_id

    job_id = await queue.enqueue(job_type="RESUME_HITL", payload=job_payload)
    return BotCallbackAck(job_id=str(job_id))


@router.post("/slack", response_model=BotCallbackAck, status_code=status.HTTP_202_ACCEPTED)
async def slack_callback(
    request: Request,
    x_slack_request_timestamp: str | None = Header(default=None),
    x_slack_signature: str | None = Header(default=None),
) -> BotCallbackAck:
    settings: Settings = request.app.state.settings
    raw_body = await request.body()
    _verify_slack_signature(
        signing_secret=settings.slack_signing_secret,
        timestamp=x_slack_request_timestamp,
        signature=x_slack_signature,
        raw_body=raw_body,
    )

    queue: TaskQueuePort | None = getattr(request.app.state, "task_queue", None)
    if queue is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Task queue not configured",
        )

    content_type = request.headers.get("content-type", "")
    if "application/x-www-form-urlencoded" in content_type:
        form = parse_qs(raw_body.decode("utf-8"))
        payload_str = form.get("payload", [""])[0]
        body = json.loads(payload_str) if payload_str else {}
    else:
        body = json.loads(raw_body.decode("utf-8"))

    actions = body.get("actions")
    if not isinstance(actions, list) or not actions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing Slack actions",
        )
    raw_value = str(actions[0].get("value", ""))
    action, token = _parse_action_data(raw_value)
    response_url = str(body["response_url"]) if body.get("response_url") is not None else None
    user = body.get("user") or {}
    reviewer_id = str(user.get("id", "unknown"))
    reviewer_name = str(user.get("name") or user.get("username") or reviewer_id)

    job_payload: dict[str, object] = {
        "token": token,
        "decision": {
            "action": action,
            "reviewer_id": reviewer_id,
            "reviewer_channel": "SLACK",
            "reviewer_name": reviewer_name,
            "comment": None,
            "decided_at": datetime.now(tz=UTC).isoformat(),
        },
    }
    if response_url:
        job_payload["response_url"] = response_url

    job_id = await queue.enqueue(job_type="RESUME_HITL", payload=job_payload)
    return BotCallbackAck(job_id=str(job_id))
