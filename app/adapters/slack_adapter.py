from __future__ import annotations

import httpx

from app.adapters.telegram_adapter import _mask_summary_value, sanitize_outbound_text
from app.domain.ports import HitlAlertPayload


def format_slack_block_kit(channel_id: str, alert: HitlAlertPayload) -> dict[str, object]:
    masked = {k: _mask_summary_value(k, v) for k, v in alert.masked_summary.items()}
    reasons = ", ".join(r.value for r in alert.reasons) or "N/A"
    clauses = ", ".join(alert.cited_clause_ids) or "Nenhuma"
    risk = str(alert.risk_score) if alert.risk_score is not None else "N/A"

    fields: list[dict[str, str]] = [
        {"type": "mrkdwn", "text": f"*Fornecedor:*\n{masked.get('vendor_name', 'N/A')}"},
        {"type": "mrkdwn", "text": f"*Documento:*\n{masked.get('vendor_tax_id', 'N/A')}"},
        {"type": "mrkdwn", "text": f"*Valor:*\n{masked.get('amount', 'N/A')}"},
        {"type": "mrkdwn", "text": f"*Vencimento:*\n{masked.get('due_date', 'N/A')}"},
        {"type": "mrkdwn", "text": f"*Centro de Custo:*\n{masked.get('cost_center', 'N/A')}"},
        {"type": "mrkdwn", "text": f"*Risk Score:*\n{risk}"},
    ]
    if "pix_key" in masked:
        fields.append({"type": "mrkdwn", "text": f"*Chave Pix:*\n{masked['pix_key']}"})
    if "iban" in masked:
        fields.append({"type": "mrkdwn", "text": f"*IBAN:*\n{masked['iban']}"})
    if "account_number" in masked:
        fields.append({"type": "mrkdwn", "text": f"*Conta:*\n{masked['account_number']}"})

    blocks: list[dict[str, object]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": "LedgerGuard — Revisão Humana Obrigatória",
            },
        },
        {"type": "section", "fields": fields},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"*Motivos:* {reasons}\n"
                    f"*Cláusulas:* {clauses}\n"
                    f"*Parecer:* {sanitize_outbound_text(alert.rationale or 'N/A')}"
                ),
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "style": "primary",
                    "text": {"type": "plain_text", "text": "Aprovar"},
                    "action_id": "ledgerguard_approve",
                    "value": f"act:approve:{alert.action_token}",
                },
                {
                    "type": "button",
                    "style": "danger",
                    "text": {"type": "plain_text", "text": "Rejeitar"},
                    "action_id": "ledgerguard_reject",
                    "value": f"act:reject:{alert.action_token}",
                },
            ],
        },
    ]

    return {
        "channel": channel_id,
        "text": f"LedgerGuard review required for {alert.payment_run_id} ({reasons})",
        "blocks": blocks,
    }


class SlackHitlAdapter:
    def __init__(
        self,
        *,
        bot_token: str,
        channel_id: str,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._bot_token = bot_token
        self._channel_id = channel_id
        self._client = client
        self._timeout_seconds = timeout_seconds

    async def send_review_alert(self, alert: HitlAlertPayload) -> str:
        payload = format_slack_block_kit(self._channel_id, alert)
        headers = {
            "Authorization": f"Bearer {self._bot_token}",
            "Content-Type": "application/json",
        }
        url = "https://slack.com/api/chat.postMessage"
        if self._client is not None:
            resp = await self._client.post(
                url, json=payload, headers=headers, timeout=self._timeout_seconds
            )
        else:
            async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        return str(data.get("ts", alert.action_token))

    async def send_callback_feedback(self, *, response_url: str, text: str) -> None:
        safe_text = sanitize_outbound_text(text)
        payload = {
            "response_type": "ephemeral",
            "replace_original": False,
            "text": safe_text,
        }
        if self._client is not None:
            resp = await self._client.post(
                response_url, json=payload, timeout=self._timeout_seconds
            )
        else:
            async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                resp = await client.post(response_url, json=payload)
        resp.raise_for_status()
