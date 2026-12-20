from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from datetime import UTC, datetime

from app.adapters.telegram_adapter import sanitize_outbound_text

correlation_id_ctx: ContextVar[str | None] = ContextVar("correlation_id", default=None)
thread_id_ctx: ContextVar[str | None] = ContextVar("thread_id", default=None)
payment_run_id_ctx: ContextVar[str | None] = ContextVar("payment_run_id", default=None)
node_name_ctx: ContextVar[str | None] = ContextVar("node_name", default=None)


class JsonPiiSanitizingFormatter(logging.Formatter):
    """Structured JSON log formatter with mandatory PII redaction and correlation context."""

    def format(self, record: logging.LogRecord) -> str:
        message = sanitize_outbound_text(record.getMessage())
        payload: dict[str, object] = {
            "timestamp": datetime.now(tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
            "correlation_id": getattr(record, "correlation_id", None) or correlation_id_ctx.get(),
            "thread_id": getattr(record, "thread_id", None) or thread_id_ctx.get(),
            "payment_run_id": getattr(record, "payment_run_id", None) or payment_run_id_ctx.get(),
            "node_name": getattr(record, "node_name", None) or node_name_ctx.get(),
        }
        latency_ms = getattr(record, "latency_ms", None)
        if latency_ms is not None:
            payload["latency_ms"] = latency_ms
        if record.exc_info:
            payload["exception"] = sanitize_outbound_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_structured_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(level.upper())
    handler = logging.StreamHandler()
    handler.setFormatter(JsonPiiSanitizingFormatter())
    root.handlers.clear()
    root.addHandler(handler)
