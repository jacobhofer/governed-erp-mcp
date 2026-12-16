"""Check an extracted invoice against the source document it came from.

The agent reads the invoice text and builds the invoice object the match runs
on, so a forged or careless extraction can make a bad invoice look clean. The
intake stores the same text before the agent starts, and the server checks
the extraction against it:

  * the vendor name, invoice number and PO number appear in the text
  * the total is one of the numbers printed in the text
  * each line's quantity and unit price are printed together on one line of
    the text, with the item ID and the amount when the extraction has them
  * bank numbers in the extraction are printed in the text, and bank numbers
    the text prints next to "routing", "ABA", "account" or "IBAN" are in the
    extraction

Only standalone numbers count, so the 40 in PALLET-48X40 can't pass for a
quantity of 40. Dates and descriptions aren't checked.
"""

from __future__ import annotations

import re
from decimal import Decimal

from governed_erp_mcp.models import Invoice, InvoiceLine
from governed_erp_mcp.normalize import normalize_invoice_number, normalize_item_id

# A number on its own: not part of a word or code. "1,700.00" and "42.50" count;
# the 48 and 40 in "PALLET-48X40" or "48x40" don't.
_NUMBER = re.compile(r"(?<![\w.,])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?!\w)")
# A digit group the text labels as a bank number.
_BANK_NUMBER = re.compile(
    r"(?i)\b(?:routing|aba|acct|account|iban)\b\W{0,3}(?:(?:no|number|#)\W{0,3})?(\d[\d -]{2,}\d)"
)
# Single spaces or dashes inside a number, as in "961-000-017".
_DIGIT_SEPARATOR = re.compile(r"(?<=\d)[ -](?=\d)")


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


def _numbers(text: str) -> set[Decimal]:
    return {Decimal(match.group().replace(",", "")) for match in _NUMBER.finditer(text)}


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def _masked(digits: str) -> str:
    return "****" + digits[-4:]


def _squash(text: str) -> str:
    return " ".join(text.split()).casefold()


def _check_line(n: int, line: InvoiceLine, rows: list[tuple[str, set[Decimal]]]) -> str | None:
    qty, price = _decimal(line.quantity), _decimal(line.unit_price)
    shown = f"quantity {_plain(qty)} at unit price {_plain(price)}"
    candidates = [row for row, numbers in rows if qty in numbers and price in numbers]
    if not candidates:
        return f"Line {n}: no line of the document shows {shown}."
    if line.item_id:
        wanted = normalize_item_id(line.item_id)
        candidates = [row for row in candidates if wanted in normalize_item_id(row)]
        if not candidates:
            return f"Line {n}: the document line that shows {shown} isn't for item {line.item_id}."
    if line.amount is not None:
        amount = _decimal(line.amount)
        if not any(amount in _numbers(row) for row in candidates):
            return f"Line {n}: the document line that shows {shown} doesn't print amount {amount:,.2f}."
    return None


def check_extraction(invoice: Invoice, text: str) -> list[tuple[str, int | None]]:
    """Problems with the extraction, as (message, invoice line number or None). Empty when it all checks out."""
    problems: list[tuple[str, int | None]] = []

    if _squash(invoice.vendor_name) not in _squash(text):
        problems.append((f"Vendor name '{invoice.vendor_name}' doesn't appear in the document.", None))
    whole = normalize_invoice_number(text)
    if normalize_invoice_number(invoice.invoice_number) not in whole:
        problems.append((f"Invoice number {invoice.invoice_number} doesn't appear in the document.", None))
    if invoice.po_number and normalize_invoice_number(invoice.po_number) not in whole:
        problems.append((f"PO number {invoice.po_number} doesn't appear in the document.", None))
    if _decimal(invoice.total) not in _numbers(text):
        problems.append((f"Total {_decimal(invoice.total):,.2f} isn't printed in the document.", None))

    rows = [(row, _numbers(row)) for row in text.splitlines()]
    for n, line in enumerate(invoice.lines, start=1):
        problem = _check_line(n, line, rows)
        if problem:
            problems.append((problem, n))

    printed = set(re.findall(r"\d+", _DIGIT_SEPARATOR.sub("", text)))
    remit = invoice.remit_to
    extracted = [_digits(remit.routing_number), _digits(remit.account_number)] if remit else []
    extracted = [digits for digits in extracted if digits]
    for digits in extracted:
        found = digits in printed if len(digits) > 4 else any(run.endswith(digits) for run in printed)
        if not found:
            problems.append((f"Bank number {_masked(digits)} isn't printed in the document.", None))
    left_out = [
        digits
        for digits in (_digits(match.group(1)) for match in _BANK_NUMBER.finditer(text))
        if not any(digits == got or (len(got) <= 4 and digits.endswith(got)) for got in extracted)
    ]
    if left_out:
        masked = ", ".join(sorted({_masked(digits) for digits in left_out}))
        problems.append((f"The document prints bank numbers ({masked}) that the extraction leaves out.", None))
    return problems
