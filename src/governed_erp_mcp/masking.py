"""Bank number masking.

Every tool result and every audit entry passes through mask() before it leaves
the process or reaches disk. Structured bank fields are cut to the last 4
digits, and any run of 8 or more digits inside free text gets the same
treatment, so an account number pasted into a summary or an invoice note
does not end up in the log in full. A document ID (sha256:<hex>) is left whole:
its hex often holds 8 digits in a row, and masking those would break the ID.
"""

from __future__ import annotations

import re
from typing import Any

BANK_KEYS = frozenset(
    {
        "account_number",
        "routing_number",
        "bank_account",
        "bank_routing",
        "aba",
        "iban",
    }
)

# A whole document ID, or a run of 8 or more digits. IDs match first, so the scan steps over them.
_ID_OR_DIGIT_RUN = re.compile(r"sha256:[0-9a-f]{64}|(?<!\d)\d{8,}(?!\d)")


def mask_number(value: Any) -> str:
    """'961000017' -> '****0017'. Idempotent: '****0017' stays '****0017'."""
    digits = re.sub(r"\D", "", str(value))
    return "****" + digits[-4:]


def mask_text(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        found = match.group()
        return found if found.startswith("sha256:") else "****" + found[-4:]

    return _ID_OR_DIGIT_RUN.sub(replace, text)


def mask(obj: Any) -> Any:
    """Return a copy of obj with bank numbers masked, recursing into dicts and lists."""
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for key, value in obj.items():
            if isinstance(key, str) and key.lower() in BANK_KEYS and value not in (None, ""):
                out[key] = mask_number(value)
            else:
                out[key] = mask(value)
        return out
    if isinstance(obj, (list, tuple)):
        return [mask(item) for item in obj]
    if isinstance(obj, str):
        return mask_text(obj)
    return obj
