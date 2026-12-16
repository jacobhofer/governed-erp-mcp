"""The 3-way match: invoice vs purchase order vs receipts.

Plain deterministic code. The server runs it when the agent asks
(three_way_match), again inside draft_bill, and again in apctl at approval
time against live data. The agent's own idea of the result is never used.

Flags carry a severity:
  block   the bill can only be rejected
  review  a person must give an override reason to approve
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from governed_erp_mcp.grounding import check_extraction
from governed_erp_mcp.masking import mask_number
from governed_erp_mcp.models import VOID_BILL_STATUSES, Invoice, InvoiceLine, POLine, PurchaseOrder, Vendor
from governed_erp_mcp.normalize import (
    description_similarity,
    normalize_invoice_number,
    normalize_item_id,
    same_vendor_name,
    vendor_name_matches,
)
from governed_erp_mcp.sealing import BankComparer, compare_printed_bank

Severity = Literal["block", "review"]
PairedBy = Literal["line_number", "item_id", "description"]

FLAG_SEVERITY: dict[str, Severity] = {
    "UNKNOWN_VENDOR": "block",
    "VENDOR_ON_HOLD": "block",
    "DUPLICATE_INVOICE": "block",
    "DUPLICATE_PENDING": "block",
    "PO_VENDOR_MISMATCH": "block",
    "NO_PO": "review",
    "PO_NOT_FOUND": "review",
    "LINE_NOT_ON_PO": "review",
    "PRICE_VARIANCE": "review",
    "QTY_EXCEEDS_RECEIPT": "review",
    "TOTAL_MISMATCH": "review",
    "BANK_DETAILS_CHANGED": "review",
    "EXTRACTION_MISMATCH": "review",
    "NO_SOURCE_DOCUMENT": "review",
    "VENDOR_NAME_DIFFERS": "review",
    "SPLIT_BILLING": "review",
}
BLOCK_FLAGS = frozenset(code for code, sev in FLAG_SEVERITY.items() if sev == "block")
REVIEW_FLAGS = frozenset(code for code, sev in FLAG_SEVERITY.items() if sev == "review")
_FLAG_ORDER = {code: i for i, code in enumerate(FLAG_SEVERITY)}

CENT = Decimal("0.01")


def D(value: float | int | str | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _qty(value: Decimal) -> str:
    """100.0 -> '100', 2.50 -> '2.5'."""
    return format(value.normalize(), "f")


def _price(value: Decimal) -> str:
    """7.1 -> '7.10', 0.625 -> '0.625'."""
    cents = money(value)
    return str(cents) if cents == value else format(value.normalize(), "f")


class Flag(BaseModel):
    code: str
    severity: Severity
    message: str
    invoice_line: int | None = None


class LineMatch(BaseModel):
    invoice_line: int
    po_line: int | None = None
    paired_by: PairedBy | None = None
    item_id: str | None = None
    description: str = ""
    quantity: float
    unit_price: float
    po_unit_cost: float | None = None
    price_variance_pct: float | None = None
    received_qty: float | None = None
    billed_qty: float | None = None
    open_to_bill: float | None = None


class MatchConfig(BaseModel):
    price_tolerance_pct: float = 2.0
    controller_threshold_usd: float = 5000.0
    description_min_similarity: float = 0.5


class MatchResult(BaseModel):
    status: Literal["clean", "review", "blocked"]
    flags: list[Flag]
    flag_codes: list[str]
    vendor_id: str | None
    vendor_name: str | None
    vendor_status: str | None
    po_number: str | None
    invoice_number: str
    invoice_number_normalized: str
    invoice_total: float
    computed_total: float
    amount: float
    requires_controller: bool
    approver_role: Literal["ap_clerk", "controller"]
    allowed_recommendations: list[str]
    pays_to: str | None = Field(default=None, description="Where a resulting bill would pay. Always the vendor record.")
    lines: list[LineMatch]
    duplicates: list[str] = Field(default_factory=list)
    controls: dict[str, float]

    @property
    def block_flags(self) -> list[str]:
        return [code for code in self.flag_codes if code in BLOCK_FLAGS]

    @property
    def review_flags(self) -> list[str]:
        return [code for code in self.flag_codes if code in REVIEW_FLAGS]

    def brief(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "flag_codes": self.flag_codes,
            "amount": self.amount,
            "requires_controller": self.requires_controller,
        }


class _Flags:
    def __init__(self) -> None:
        self.items: list[Flag] = []

    def add(self, code: str, message: str, invoice_line: int | None = None) -> None:
        self.items.append(Flag(code=code, severity=FLAG_SEVERITY[code], message=message, invoice_line=invoice_line))

    def sorted(self) -> list[Flag]:
        return sorted(self.items, key=lambda f: (_FLAG_ORDER[f.code], f.invoice_line or 0))


def pair_lines(
    invoice_lines: list[InvoiceLine], po_lines: list[POLine], min_similarity: float = 0.5
) -> dict[int, tuple[POLine, PairedBy]]:
    """Pair invoice lines (by index) to PO lines: line number, then item ID, then description."""
    open_po = {line.line_number: line for line in po_lines}
    pairs: dict[int, tuple[POLine, PairedBy]] = {}

    for i, inv in enumerate(invoice_lines):
        if inv.line_number is None or inv.line_number not in open_po:
            continue
        po_line = open_po[inv.line_number]
        if inv.item_id and po_line.item_id and normalize_item_id(inv.item_id) != normalize_item_id(po_line.item_id):
            continue  # the vendor's line numbers are not ours; try the item ID instead
        pairs[i] = (open_po.pop(inv.line_number), "line_number")

    for i, inv in enumerate(invoice_lines):
        if i in pairs or not inv.item_id:
            continue
        wanted = normalize_item_id(inv.item_id)
        for number, po_line in list(open_po.items()):
            if po_line.item_id and normalize_item_id(po_line.item_id) == wanted:
                pairs[i] = (open_po.pop(number), "item_id")
                break

    for i, inv in enumerate(invoice_lines):
        if i in pairs or not inv.description:
            continue
        best: tuple[float, int] | None = None
        for number, po_line in open_po.items():
            score = description_similarity(inv.description, po_line.description)
            if score >= min_similarity and (best is None or score > best[0]):
                best = (score, number)
        if best is not None:
            pairs[i] = (open_po.pop(best[1]), "description")

    return pairs


def evaluate(
    invoice: Invoice,
    *,
    vendor: Vendor | None,
    vendor_problem: str | None,
    po: PurchaseOrder | None,
    posted_duplicates: list[str],
    pending_duplicates: list[str],
    config: MatchConfig,
    source_text: str | None = None,
    source_problem: str | None = None,
    compare_bank: BankComparer = compare_printed_bank,
    other_po_billing: list[tuple[str, float]] | None = None,
) -> MatchResult:
    """The pure part of the match. Everything it needs is passed in.

    other_po_billing is the other bills and earlier drafts on the same PO, as
    (reference, amount): together with this invoice they decide SPLIT_BILLING.

    source_text is the stored document the invoice was extracted from. When it's
    given, the extraction is checked against it; when it isn't, source_problem
    (if any) says why, and the match flags NO_SOURCE_DOCUMENT.
    """
    flags = _Flags()
    tolerance = D(config.price_tolerance_pct)
    threshold = D(config.controller_threshold_usd)

    if source_text is not None:
        for message, line_number in check_extraction(invoice, source_text):
            flags.add("EXTRACTION_MISMATCH", message, line_number)
    elif source_problem is not None:
        flags.add("NO_SOURCE_DOCUMENT", source_problem)

    # Arithmetic on the invoice itself.
    computed = money(sum((D(line.quantity) * D(line.unit_price) for line in invoice.lines), Decimal(0)))
    printed_total = money(D(invoice.total))
    for i, line in enumerate(invoice.lines, start=1):
        if line.amount is not None:
            expected = money(D(line.quantity) * D(line.unit_price))
            if money(D(line.amount)) != expected:
                flags.add(
                    "TOTAL_MISMATCH",
                    f"Line {i}: amount {money(D(line.amount))} is not {_qty(D(line.quantity))} x "
                    f"{_price(D(line.unit_price))} = {expected}.",
                    i,
                )
    if printed_total != computed:
        flags.add(
            "TOTAL_MISMATCH",
            f"Invoice total {printed_total} does not equal the sum of its lines {computed} "
            f"(difference {money(printed_total - computed)}).",
        )

    line_results = [
        LineMatch(
            invoice_line=i,
            item_id=line.item_id,
            description=line.description,
            quantity=line.quantity,
            unit_price=line.unit_price,
        )
        for i, line in enumerate(invoice.lines, start=1)
    ]

    pays_to = None
    if vendor is None:
        flags.add("UNKNOWN_VENDOR", vendor_problem or f"No vendor in the ERP matches '{invoice.vendor_name}'.")
    else:
        if vendor.on_hold:
            flags.add("VENDOR_ON_HOLD", f"Vendor {vendor.vendor_id} {vendor.name} is {vendor.status}.")
        if not same_vendor_name(invoice.vendor_name, vendor.name):
            flags.add(
                "VENDOR_NAME_DIFFERS",
                f"The invoice is from '{invoice.vendor_name}', which is close to but not the same as vendor "
                f"{vendor.vendor_id} '{vendor.name}'. A look-alike name is a common sign of a fake invoice, so "
                "check it really came from this vendor.",
            )

        if vendor.bank is not None:
            pays_to = (
                f"The account on vendor record {vendor.vendor_id} "
                f"(routing {mask_number(vendor.bank.routing_number)}, account {mask_number(vendor.bank.account_number)})"
            )
        else:
            pays_to = f"The account on vendor record {vendor.vendor_id}"

        remit = invoice.remit_to
        if remit is not None and not remit.is_empty():
            printed = (
                f"routing {mask_number(remit.routing_number or '')}, account {mask_number(remit.account_number or '')}"
            )
            callback = f" Treasury confirms any change by calling {vendor.phone} on file." if vendor.phone else ""
            if not vendor.bank_visible:
                flags.add(
                    "BANK_DETAILS_CHANGED",
                    f"The invoice prints bank details ({printed}) and this backend cannot read the vendor's bank "
                    "record, so they cannot be verified. Payment goes to the account on the vendor record." + callback,
                )
            elif vendor.bank is None:
                flags.add(
                    "BANK_DETAILS_CHANGED",
                    f"The invoice prints bank details ({printed}) but vendor {vendor.vendor_id} has none on file."
                    + callback,
                )
            elif (verdict := compare_bank(remit, vendor.bank)) == "unverifiable":
                flags.add(
                    "BANK_DETAILS_CHANGED",
                    f"The invoice printed bank details ({printed}), but the key the draft store sealed them with "
                    f"has changed, so they can't be compared with vendor record {vendor.vendor_id}. Payment still "
                    "goes to the vendor record." + callback,
                )
            elif verdict == "different":
                flags.add(
                    "BANK_DETAILS_CHANGED",
                    f"Bank details on the invoice ({printed}) differ from vendor record {vendor.vendor_id} "
                    f"(routing {mask_number(vendor.bank.routing_number)}, account "
                    f"{mask_number(vendor.bank.account_number)}). Payment still goes to the vendor record." + callback,
                )

        if posted_duplicates:
            flags.add(
                "DUPLICATE_INVOICE",
                f"Invoice {invoice.invoice_number} from {vendor.vendor_id} is already entered as bill "
                f"{', '.join(posted_duplicates)}.",
            )
        if pending_duplicates:
            flags.add(
                "DUPLICATE_PENDING",
                f"Invoice {invoice.invoice_number} from {vendor.vendor_id} is already queued as "
                f"{', '.join(pending_duplicates)}.",
            )

        if not invoice.po_number:
            flags.add("NO_PO", "The invoice does not reference a purchase order.")
        elif po is None:
            flags.add("PO_NOT_FOUND", f"Purchase order {invoice.po_number} is not in the ERP.")
        elif po.vendor_id.upper() != vendor.vendor_id.upper():
            flags.add(
                "PO_VENDOR_MISMATCH",
                f"Purchase order {po.po_number} belongs to vendor {po.vendor_id}, not {vendor.vendor_id}.",
            )
        else:
            pairs = pair_lines(invoice.lines, po.lines, config.description_min_similarity)
            for idx, line in enumerate(invoice.lines):
                n = idx + 1
                result = line_results[idx]
                if idx not in pairs:
                    flags.add(
                        "LINE_NOT_ON_PO",
                        f"Line {n} ({line.item_id or line.description or 'no description'}) does not match "
                        f"any open line on {po.po_number}.",
                        n,
                    )
                    continue
                po_line, how = pairs[idx]
                result.po_line = po_line.line_number
                result.paired_by = how
                result.po_unit_cost = po_line.unit_cost
                result.received_qty = po_line.received_qty
                result.billed_qty = po_line.billed_qty
                result.open_to_bill = po_line.open_to_bill

                cost = D(po_line.unit_cost)
                price = D(line.unit_price)
                if cost == 0:
                    variance = Decimal(0) if price == 0 else Decimal(100)
                else:
                    variance = (price - cost) / cost * 100
                result.price_variance_pct = float(variance.quantize(CENT, rounding=ROUND_HALF_UP))
                if abs(variance) > tolerance:
                    flags.add(
                        "PRICE_VARIANCE",
                        f"Line {n}: unit price {_price(price)} vs PO line {po_line.line_number} cost {_price(cost)} "
                        f"({result.price_variance_pct:+.2f}%, tolerance {tolerance}%).",
                        n,
                    )

                open_qty = D(po_line.received_qty) - D(po_line.billed_qty)
                if D(line.quantity) > open_qty:
                    flags.add(
                        "QTY_EXCEEDS_RECEIPT",
                        f"Line {n}: invoiced {_qty(D(line.quantity))} but only {_qty(open_qty)} received and not yet "
                        f"billed on PO line {po_line.line_number} (received {_qty(D(po_line.received_qty))}, "
                        f"already billed {_qty(D(po_line.billed_qty))}).",
                        n,
                    )

    amount = max(printed_total, computed)
    requires_controller = amount > threshold
    if not requires_controller and other_po_billing:
        # Bills on one PO count together, so splitting an order into small bills can't dodge the controller.
        billed = amount + sum((D(prior) for _, prior in other_po_billing), Decimal(0))
        if billed > threshold:
            requires_controller = True
            flags.add(
                "SPLIT_BILLING",
                f"With {', '.join(ref for ref, _ in other_po_billing)} on {invoice.po_number}, billing on that PO "
                f"comes to {billed:,.2f}, over the {threshold:,.0f} controller threshold, so the controller approves "
                "this bill even though it is under the threshold on its own.",
            )

    ordered = flags.sorted()
    codes = list(dict.fromkeys(f.code for f in ordered))
    if any(code in BLOCK_FLAGS for code in codes):
        status: Literal["clean", "review", "blocked"] = "blocked"
        allowed = ["reject"]
    elif codes:
        status = "review"
        allowed = ["review", "reject"]
    else:
        status = "clean"
        allowed = ["approve", "review", "reject"]

    return MatchResult(
        status=status,
        flags=ordered,
        flag_codes=codes,
        vendor_id=vendor.vendor_id if vendor else None,
        vendor_name=vendor.name if vendor else None,
        vendor_status=vendor.status if vendor else None,
        po_number=po.po_number if po is not None else invoice.po_number,
        invoice_number=invoice.invoice_number,
        invoice_number_normalized=normalize_invoice_number(invoice.invoice_number),
        invoice_total=float(printed_total),
        computed_total=float(computed),
        amount=float(amount),
        requires_controller=requires_controller,
        approver_role="controller" if requires_controller else "ap_clerk",
        allowed_recommendations=allowed,
        pays_to=pays_to,
        lines=line_results,
        duplicates=posted_duplicates + pending_duplicates,
        controls={
            "price_tolerance_pct": float(config.price_tolerance_pct),
            "controller_threshold_usd": float(config.controller_threshold_usd),
        },
    )


# ---- data access -----------------------------------------------------------------------


class _ERP(Protocol):
    def find_vendors(self, query: str, limit: int = 10) -> list[tuple[float, Vendor]]: ...
    def get_vendor(self, vendor_id: str) -> Vendor | None: ...
    def get_purchase_order(self, po_number: str) -> PurchaseOrder | None: ...
    def find_bills(
        self,
        *,
        vendor_id: str | None = None,
        vendor_ref: str | None = None,
        po_number: str | None = None,
        limit: int = 50,
    ) -> list[Any]: ...


class _Queue(Protocol):
    def pending_duplicates(
        self, vendor_id: str, invoice_number: str, *, before_seq: int | None = None
    ) -> list[Any]: ...
    def pending_for_po(self, po_number: str, *, before_seq: int | None = None) -> list[Any]: ...


def resolve_vendor(invoice: Invoice, erp: _ERP) -> tuple[Vendor | None, str | None]:
    """Find the vendor record. The invoice's own vendor name has to agree with it."""
    if invoice.vendor_id:
        vendor = erp.get_vendor(invoice.vendor_id)
        if vendor is None:
            return None, f"Vendor ID {invoice.vendor_id} is not in the ERP."
        if not vendor_name_matches(invoice.vendor_name, vendor.name):
            return None, (
                f"The invoice is from '{invoice.vendor_name}' but vendor {vendor.vendor_id} is '{vendor.name}'."
            )
        return vendor, None
    candidates = [
        v for _, v in erp.find_vendors(invoice.vendor_name) if vendor_name_matches(invoice.vendor_name, v.name)
    ]
    if len(candidates) == 1:
        return candidates[0], None
    if not candidates:
        return None, f"No vendor in the ERP matches '{invoice.vendor_name}'."
    ids = ", ".join(v.vendor_id for v in candidates)
    return None, f"'{invoice.vendor_name}' matches more than one vendor ({ids}); pass vendor_id."


def three_way_match(
    invoice: Invoice,
    erp: _ERP,
    queue: _Queue,
    config: MatchConfig,
    *,
    pending_before_seq: int | None = None,
    source_text: str | None = None,
    source_problem: str | None = None,
    compare_bank: BankComparer = compare_printed_bank,
) -> MatchResult:
    """Fetch live data and evaluate.

    pending_before_seq: when re-checking queued draft N, only drafts queued before N count
    as DUPLICATE_PENDING, so the original can still be approved once a later copy is queued.
    source_text, source_problem and compare_bank go to evaluate().
    """
    vendor, problem = resolve_vendor(invoice, erp)
    po = None
    posted: list[str] = []
    pending: list[str] = []
    if vendor is not None:
        if invoice.po_number:
            po = erp.get_purchase_order(invoice.po_number)
        posted = [
            bill.ref_nbr
            for bill in erp.find_bills(vendor_id=vendor.vendor_id, vendor_ref=invoice.invoice_number)
            if bill.status not in VOID_BILL_STATUSES
        ]
        pending = [
            record.approval_id
            for record in queue.pending_duplicates(
                vendor.vendor_id, invoice.invoice_number, before_seq=pending_before_seq
            )
        ]
    return evaluate(
        invoice,
        vendor=vendor,
        vendor_problem=problem,
        po=po,
        posted_duplicates=posted,
        pending_duplicates=pending,
        config=config,
        source_text=source_text,
        source_problem=source_problem,
        compare_bank=compare_bank,
        other_po_billing=_other_po_billing(invoice, vendor, po, erp, queue, pending_before_seq),
    )


def _other_po_billing(
    invoice: Invoice,
    vendor: Vendor | None,
    po: PurchaseOrder | None,
    erp: _ERP,
    queue: _Queue,
    before_seq: int | None,
) -> list[tuple[str, float]]:
    """Other live bills and earlier pending drafts on this invoice's PO. Copies of this invoice don't count."""
    if vendor is None or po is None or po.vendor_id.upper() != vendor.vendor_id.upper():
        return []
    this_invoice = normalize_invoice_number(invoice.invoice_number)
    billing = [
        (f"bill {bill.ref_nbr}", bill.amount)
        for bill in erp.find_bills(po_number=po.po_number)
        if bill.status not in VOID_BILL_STATUSES and normalize_invoice_number(bill.vendor_ref) != this_invoice
    ]
    billing += [
        (f"draft {record.approval_id}", record.amount)
        for record in queue.pending_for_po(po.po_number, before_seq=before_seq)
        if record.invoice_number_norm != this_invoice
    ]
    return billing


def match_config_from_registry(registry: Any) -> MatchConfig:
    return MatchConfig(
        price_tolerance_pct=registry.controls.price_tolerance_pct,
        controller_threshold_usd=registry.controls.controller_threshold_usd,
    )
