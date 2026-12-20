from __future__ import annotations

import re

from app.domain.models import ChargeWebhookPayload

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_EMAIL_RE = re.compile(r"^([^@\s]+)@([^@\s]+)$")
_PHONE_RE = re.compile(r"^\+?\d{10,15}$")


def mask_cpf(raw: str) -> str:
    digits = re.sub(r"\D", "", raw)
    if len(digits) != 11:
        return "***.***.***-**"
    return f"***.{digits[3:6]}.{digits[6:9]}-**"


def mask_cnpj(raw: str) -> str:
    digits = re.sub(r"\D", "", raw)
    if len(digits) != 14:
        return "**.***.***/****-**"
    return f"**.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-**"


def mask_tax_id(raw: str) -> str:
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11:
        return mask_cpf(digits)
    if len(digits) == 14:
        return mask_cnpj(digits)
    return "***REDACTED***"


def mask_pix_key(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""

    email_match = _EMAIL_RE.match(value)
    if email_match:
        local, domain = email_match.groups()
        prefix = local[:2] if len(local) >= 2 else local[:1]
        return f"{prefix}***@{domain}"

    if _UUID_RE.match(value):
        return f"{value[:4]}****-****-****-****-********{value[-4:]}"

    digits = re.sub(r"\D", "", value)
    if value.startswith("+") and _PHONE_RE.match(re.sub(r"[\s\-()]", "", value)):
        ddi = f"+{digits[:2]}"
        return f"{ddi}{'*' * max(len(digits) - 6, 4)}{digits[-4:]}"

    if len(digits) == 11 and not value.startswith("+"):
        return mask_cpf(digits)
    if len(digits) == 14:
        return mask_cnpj(digits)
    if _PHONE_RE.match(re.sub(r"[\s\-()]", "", value)):
        return f"{'*' * max(len(digits) - 4, 4)}{digits[-4:]}"

    if len(value) <= 6:
        return "***"
    return f"{value[:2]}{'*' * (len(value) - 4)}{value[-2:]}"


def mask_iban_or_account(raw: str) -> str:
    compact = re.sub(r"\s+", "", raw.strip())
    if len(compact) <= 8:
        return f"{'*' * max(len(compact) - 2, 2)}{compact[-2:]}"
    return f"{compact[:4]}{'*' * (len(compact) - 8)}{compact[-4:]}"


def mask_sensitive_fields(charge: ChargeWebhookPayload) -> dict[str, str]:
    dest = charge.destination
    masked: dict[str, str] = {
        "vendor_id": charge.vendor_id,
        "vendor_name": charge.vendor_name,
        "vendor_tax_id": mask_tax_id(charge.vendor_tax_id),
        "invoice_number": charge.invoice_number,
        "cost_center": charge.cost_center,
        "category": charge.category,
        "amount": f"{charge.currency} {charge.amount:.2f}",
        "issue_date": charge.issue_date.isoformat(),
        "due_date": charge.due_date.isoformat(),
        "payment_method": dest.method,
    }
    if dest.pix_key:
        masked["pix_key"] = mask_pix_key(dest.pix_key)
    if dest.iban:
        masked["iban"] = mask_iban_or_account(dest.iban)
    if dest.bank_code:
        masked["bank_code"] = dest.bank_code
    if dest.branch:
        masked["branch"] = f"**{dest.branch[-2:]}" if len(dest.branch) >= 2 else "***"
    if dest.account_number:
        masked["account_number"] = mask_iban_or_account(dest.account_number)
    return masked


def collect_raw_pii_values(charge: ChargeWebhookPayload) -> list[str]:
    values: list[str] = [charge.vendor_tax_id]
    digits = re.sub(r"\D", "", charge.vendor_tax_id)
    if digits and digits != charge.vendor_tax_id:
        values.append(digits)
    if charge.destination.pix_key:
        values.append(charge.destination.pix_key)
    if charge.destination.iban:
        values.append(charge.destination.iban)
    if charge.destination.account_number:
        values.append(charge.destination.account_number)
    return [v for v in values if v]


def sanitize_text_for_pii(text: str, raw_values: list[str]) -> str:
    sanitized = text
    for raw in raw_values:
        if raw and raw in sanitized:
            sanitized = sanitized.replace(raw, "***REDACTED***")
    return sanitized
