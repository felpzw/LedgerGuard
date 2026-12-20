from __future__ import annotations

import re

import httpx

from app.domain.masking import mask_cnpj, mask_cpf, mask_iban_or_account, mask_pix_key
from app.domain.ports import HitlAlertPayload

TELEGRAM_MAX_CALLBACK_BYTES = 64

_CPF_RE = re.compile(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b")
_CNPJ_RE = re.compile(r"\b\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{10,30}\b")
_PHONE_RE = re.compile(r"\+\d{10,15}\b")


def sanitize_outbound_text(text: str) -> str:
    """Defense-in-depth redaction for any free text leaving the domain to chat."""
    out = _UUID_RE.sub(lambda m: mask_pix_key(m.group(0)), text)
    out = _EMAIL_RE.sub(lambda m: mask_pix_key(m.group(0)), out)
    out = _IBAN_RE.sub(lambda m: mask_iban_or_account(m.group(0)), out)
    out = _PHONE_RE.sub(lambda m: mask_pix_key(m.group(0)), out)
    out = _CNPJ_RE.sub(lambda m: mask_cnpj(m.group(0)), out)
    out = _CPF_RE.sub(lambda m: mask_cpf(m.group(0)), out)
    return out


def _mask_summary_value(key: str, value: str) -> str:
    if key == "vendor_tax_id":
        return sanitize_outbound_text(value) if "*" in value else mask_cnpj(value)
    if key == "pix_key":
        return sanitize_outbound_text(value) if "*" in value else mask_pix_key(value)
    if key in ("iban", "account_number"):
        return sanitize_outbound_text(value) if "*" in value else mask_iban_or_account(value)
    return sanitize_outbound_text(value)


def build_callback_data(action: str, token: str) -> str:
    cb = f"act:{action}:{token}"
    if len(cb.encode("utf-8")) > TELEGRAM_MAX_CALLBACK_BYTES:
        raise ValueError(
            f"Telegram callback_data exceeds {TELEGRAM_MAX_CALLBACK_BYTES} bytes: {len(cb)}"
        )
    return cb


def format_telegram_payload(chat_id: str, alert: HitlAlertPayload) -> dict[str, object]:
    masked = {k: _mask_summary_value(k, v) for k, v in alert.masked_summary.items()}
    reasons = ", ".join(r.value for r in alert.reasons) or "N/A"
    clauses = ", ".join(alert.cited_clause_ids) or "Nenhuma"
    risk = str(alert.risk_score) if alert.risk_score is not None else "N/A"

    lines = [
        "LedgerGuard — Revisão Humana Obrigatória",
        f"Run: {alert.payment_run_id}",
        f"Fornecedor: {masked.get('vendor_name', 'N/A')} ({masked.get('vendor_tax_id', 'N/A')})",
        f"Valor: {masked.get('amount', 'N/A')} | Venc.: {masked.get('due_date', 'N/A')}",
        f"Centro de Custo: {masked.get('cost_center', 'N/A')}",
        f"Método: {masked.get('payment_method', 'N/A')}",
    ]
    if "pix_key" in masked:
        lines.append(f"Chave Pix: {masked['pix_key']}")
    if "iban" in masked:
        lines.append(f"IBAN: {masked['iban']}")
    if "account_number" in masked:
        lines.append(f"Conta: {masked['account_number']}")
    lines.extend(
        [
            f"Motivos: {reasons}",
            f"Risk Score: {risk}",
            f"Cláusulas: {clauses}",
        ]
    )
    if alert.rationale:
        lines.append(f"Parecer: {sanitize_outbound_text(alert.rationale)}")

    text = "\n".join(lines)
    return {
        "chat_id": chat_id,
        "text": text,
        "reply_markup": {
            "inline_keyboard": [
                [
                    {
                        "text": "Aprovar",
                        "callback_data": build_callback_data("approve", alert.action_token),
                    },
                    {
                        "text": "Rejeitar",
                        "callback_data": build_callback_data("reject", alert.action_token),
                    },
                ]
            ]
        },
    }


class TelegramHitlAdapter:
    def __init__(
        self,
        *,
        bot_token: str,
        chat_id: str,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._client = client
        self._timeout_seconds = timeout_seconds

    async def send_review_alert(self, alert: HitlAlertPayload) -> str:
        payload = format_telegram_payload(self._chat_id, alert)
        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        if self._client is not None:
            resp = await self._client.post(url, json=payload, timeout=self._timeout_seconds)
        else:
            async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                resp = await client.post(url, json=payload)
        resp.raise_for_status()
        data = resp.json()
        result = data.get("result", {})
        return str(result.get("message_id", alert.action_token))

    async def answer_callback_query(self, *, callback_query_id: str, text: str) -> None:
        safe_text = sanitize_outbound_text(text)[:200]
        payload = {
            "callback_query_id": callback_query_id,
            "text": safe_text,
            "show_alert": False,
        }
        url = f"https://api.telegram.org/bot{self._bot_token}/answerCallbackQuery"
        if self._client is not None:
            resp = await self._client.post(url, json=payload, timeout=self._timeout_seconds)
        else:
            async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                resp = await client.post(url, json=payload)
        resp.raise_for_status()
