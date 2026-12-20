from __future__ import annotations

import hashlib
import hmac
import time


class WebhookAuthError(Exception):
    """Raised when HMAC signature or timestamp validation fails."""


def compute_hmac_signature(*, secret: str, timestamp: str, raw_body: bytes) -> str:
    signed_payload = f"{timestamp}.".encode() + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_hmac_request(
    *,
    secret: str,
    signature_header: str | None,
    timestamp_header: str | None,
    raw_body: bytes,
    max_skew_seconds: int = 300,
    now_epoch: float | None = None,
) -> None:
    if not signature_header or not timestamp_header:
        raise WebhookAuthError("Missing HMAC signature or timestamp header")

    try:
        ts_value = int(timestamp_header)
    except ValueError as exc:
        raise WebhookAuthError("Malformed timestamp header") from exc

    current_ts = int(now_epoch if now_epoch is not None else time.time())
    if abs(current_ts - ts_value) > max_skew_seconds:
        raise WebhookAuthError("Webhook timestamp outside allowed anti-replay window")

    if not signature_header.startswith("sha256="):
        raise WebhookAuthError("Unsupported signature scheme")

    expected = compute_hmac_signature(
        secret=secret, timestamp=timestamp_header, raw_body=raw_body
    )
    if not hmac.compare_digest(expected, signature_header):
        raise WebhookAuthError("Invalid HMAC signature")
