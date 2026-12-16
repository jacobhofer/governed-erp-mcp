"""Bank numbers printed on an invoice: compare them with the vendor record, and seal them for storage.

The approval step re-checks printed bank numbers against the live vendor record,
so the draft store can't just drop them. It keeps the last 4 digits for people
to read, plus an HMAC-SHA256 of each full number. At approval the gate hashes
the vendor record's numbers with the same key and compares the hashes.

The key is 32 random bytes: GEM_BANK_KEY (64 hex characters) when set, else
bank.key next to the approval queue, created on first use. If the key changes,
sealed numbers can't be compared any more, and the match flags them for a person.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from governed_erp_mcp.config import ConfigError
from governed_erp_mcp.masking import mask_number
from governed_erp_mcp.models import BankAccount, Invoice, RemitTo

KEY_ENV = "GEM_BANK_KEY"
FIELDS = ("routing_number", "account_number")

BankVerdict = Literal["same", "different", "unverifiable"]
BankComparer = Callable[[RemitTo, BankAccount], BankVerdict]


def _digits(value: str | None) -> str:
    return "".join(ch for ch in (value or "") if ch.isdigit())


def same_number(printed: str | None, on_file: str | None) -> bool:
    """Compare by digits. A printed number of 4 digits or fewer (already masked) compares to the tail."""
    p, f = _digits(printed), _digits(on_file)
    if not p:
        return True  # nothing printed, nothing to compare
    if len(p) <= 4:
        return f.endswith(p)
    return p == f


def compare_printed_bank(remit: RemitTo, bank: BankAccount) -> BankVerdict:
    """Compare bank numbers as printed, in full."""
    same = all(same_number(getattr(remit, field), getattr(bank, field)) for field in FIELDS)
    return "same" if same else "different"


def _parse_key(text: str, where: str) -> bytes:
    try:
        key = bytes.fromhex(text.strip())
    except ValueError as exc:
        raise ConfigError(f"{where} must be 64 hex characters") from exc
    if len(key) != 32:
        raise ConfigError(f"{where} must be 64 hex characters")
    return key


def load_key(path: Path) -> bytes:
    """GEM_BANK_KEY when set; else the key file, created with a new random key if there is none."""
    configured = os.environ.get(KEY_ENV, "").strip()
    if configured:
        return _parse_key(configured, KEY_ENV)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        draft = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        draft.write_text(secrets.token_hex(32), encoding="ascii")
        draft.chmod(0o600)  # owner only, where the OS supports it
        try:
            os.link(draft, path)  # fails if another process made the key first; then we use theirs
        except FileExistsError:
            pass
        finally:
            draft.unlink()
    return _parse_key(path.read_text(encoding="ascii"), str(path))


def key_id(key: bytes) -> str:
    """A short fingerprint of the key, stored with the hashes to tell a changed key from a changed number."""
    return hashlib.sha256(b"key-id:" + key).hexdigest()[:16]


def bank_hash(number: str | None, key: bytes) -> str:
    return hmac.new(key, _digits(number).encode("ascii"), hashlib.sha256).hexdigest()


def seal_invoice(invoice: Invoice, key: bytes) -> tuple[Invoice, dict[str, str]]:
    """The invoice with printed bank numbers cut to the last 4 digits, plus keyed hashes of the full numbers.

    A number of 4 digits or fewer is already masked on the invoice, so it is kept as printed.
    """
    remit = invoice.remit_to
    if remit is None:
        return invoice, {}
    hashes: dict[str, str] = {}
    masked: dict[str, str] = {}
    for field in FIELDS:
        digits = _digits(getattr(remit, field))
        if len(digits) > 4:
            hashes[field] = bank_hash(digits, key)
            masked[field] = mask_number(digits)
    if not hashes:
        return invoice, {}
    hashes["key_id"] = key_id(key)
    return invoice.model_copy(update={"remit_to": remit.model_copy(update=masked)}), hashes


def sealed_comparer(hashes: dict[str, str], key: bytes) -> BankComparer:
    """Compare a sealed remit-to with a vendor record by keyed hash."""

    def compare(remit: RemitTo, bank: BankAccount) -> BankVerdict:
        if not hashes:
            return compare_printed_bank(remit, bank)
        if not hmac.compare_digest(hashes.get("key_id", ""), key_id(key)):
            return "unverifiable"
        for field in FIELDS:
            on_file = getattr(bank, field)
            if field in hashes:
                if not hmac.compare_digest(hashes[field], bank_hash(on_file, key)):
                    return "different"
            elif not same_number(getattr(remit, field), on_file):
                return "different"
        return "same"

    return compare
