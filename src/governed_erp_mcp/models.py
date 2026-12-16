"""Data shapes shared by the ERP backends, the match engine and the tools.

Field names follow plain English rather than Acumatica's DAC names; each
backend maps its own fields onto these. Money and quantities are floats at the
edges (so tool schemas say "number") and Decimals inside the match engine.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from governed_erp_mcp.masking import mask

# Vendor statuses that stop a bill from being entered. Acumatica uses these values.
VENDOR_HOLD_STATUSES = frozenset({"On Hold", "Hold Payments", "Inactive"})

# Bill statuses that no longer count for duplicate checks.
VOID_BILL_STATUSES = frozenset({"Voided", "Rejected", "Canceled", "Cancelled"})

# Limits on the numbers in an extracted invoice. No real invoice comes close. They
# keep out inf, nan and absurd values, so the match's Decimal math (28 significant
# digits) can always round to the cent: 500 lines x 1e9 x 1e9 is about 5e20.
MAX_LINES = 500
MAX_QUANTITY = 1_000_000_000
MAX_UNIT_PRICE = 1_000_000_000
MAX_AMOUNT = 1_000_000_000_000


class BankAccount(BaseModel):
    bank_name: str | None = None
    routing_number: str
    account_number: str


class Vendor(BaseModel):
    vendor_id: str
    name: str
    status: str = "Active"
    terms: str | None = None
    currency: str = "USD"
    phone: str | None = Field(default=None, description="Phone number on file, used for bank change call-backs")
    bank: BankAccount | None = None
    bank_visible: bool = Field(
        default=True,
        description="False when the backend cannot read vendor bank details (Acumatica Default endpoint).",
    )

    @property
    def on_hold(self) -> bool:
        return self.status in VENDOR_HOLD_STATUSES

    def public(self) -> dict[str, Any]:
        """The shape tools return: bank numbers masked to the last 4."""
        data = self.model_dump()
        if not self.bank_visible:
            data["bank"] = "not available from this backend"
        return mask(data)


class POLine(BaseModel):
    line_number: int
    item_id: str | None = None
    description: str = ""
    uom: str | None = None
    ordered_qty: float
    unit_cost: float
    received_qty: float = 0.0
    billed_qty: float = 0.0

    @property
    def open_to_bill(self) -> float:
        return round(self.received_qty - self.billed_qty, 6)


class PurchaseOrder(BaseModel):
    po_number: str
    po_type: str = "Normal"
    vendor_id: str
    status: str = "Open"
    order_date: str | None = None
    currency: str = "USD"
    description: str | None = None
    lines: list[POLine] = Field(default_factory=list)

    def public(self) -> dict[str, Any]:
        data = self.model_dump()
        for line, raw in zip(data["lines"], self.lines, strict=True):
            line["open_to_bill"] = raw.open_to_bill
            line["extended_cost"] = round(raw.ordered_qty * raw.unit_cost, 2)
        data["total"] = round(sum(line.ordered_qty * line.unit_cost for line in self.lines), 2)
        return data


class BillLine(BaseModel):
    po_number: str | None = None
    po_line: int | None = None
    item_id: str | None = None
    description: str = ""
    quantity: float
    unit_cost: float

    @property
    def amount(self) -> float:
        return round(self.quantity * self.unit_cost, 2)


class Bill(BaseModel):
    ref_nbr: str
    doc_type: str = "Bill"
    vendor_id: str
    vendor_ref: str = Field(description="The vendor's invoice number")
    date: str | None = None
    description: str | None = None
    amount: float
    status: str
    hold: bool = False
    approval_id: str | None = None
    lines: list[BillLine] = Field(default_factory=list)

    def public(self) -> dict[str, Any]:
        data = self.model_dump()
        data["source"] = "erp"
        return mask(data)


class NewBill(BaseModel):
    """What create_bill accepts.

    There is deliberately no remit-to or bank field here. A bill pays whatever
    account is on the vendor record, so nothing printed on an invoice can
    redirect a payment.
    """

    model_config = ConfigDict(extra="forbid")

    vendor_id: str
    vendor_ref: str
    date: str | None = None
    description: str = ""
    lines: list[BillLine] = Field(min_length=1)
    hold: bool = True
    approval_id: str | None = None

    @property
    def amount(self) -> float:
        return round(sum(line.amount for line in self.lines), 2)


# ---- Invoice, as the agent extracts it -------------------------------------------------


class RemitTo(BaseModel):
    bank_name: str | None = Field(default=None, description="Bank name printed on the invoice, if any")
    routing_number: str | None = Field(default=None, description="Routing number printed on the invoice, if any")
    account_number: str | None = Field(default=None, description="Account number printed on the invoice, if any")

    def is_empty(self) -> bool:
        return not (self.routing_number or self.account_number)


class InvoiceLine(BaseModel):
    line_number: int | None = Field(default=None, description="PO line number, if the invoice prints one")
    item_id: str | None = Field(default=None, description="Item or SKU code exactly as printed")
    description: str = Field(default="", description="Line description exactly as printed")
    quantity: float = Field(ge=0, le=MAX_QUANTITY, allow_inf_nan=False, description="Quantity billed on this line")
    unit_price: float = Field(
        ge=0, le=MAX_UNIT_PRICE, allow_inf_nan=False, description="Unit price billed on this line"
    )
    amount: float | None = Field(
        default=None,
        ge=-MAX_AMOUNT,
        le=MAX_AMOUNT,
        allow_inf_nan=False,
        description="Line amount as printed, if printed",
    )


class Invoice(BaseModel):
    """A vendor invoice as extracted from the document. All of it is untrusted."""

    vendor_id: str | None = Field(
        default=None, description="Vendor ID from find_vendor, or null when no vendor matched"
    )
    vendor_name: str = Field(min_length=1, description="Vendor name exactly as printed")
    invoice_number: str = Field(min_length=1, description="The vendor's invoice number exactly as printed")
    invoice_date: str | None = Field(default=None, description="Invoice date as YYYY-MM-DD")
    po_number: str | None = Field(
        default=None, description="Purchase order number, or null if the invoice has none"
    )
    currency: str = "USD"
    lines: list[InvoiceLine] = Field(min_length=1, max_length=MAX_LINES)
    total: float = Field(ge=0, le=MAX_AMOUNT, allow_inf_nan=False, description="Invoice total as printed")
    remit_to: RemitTo | None = Field(
        default=None, description="Bank details printed on the invoice, if any. Never used to pay; only compared."
    )

    def public(self) -> dict[str, Any]:
        return mask(self.model_dump())


Recommendation = Literal["approve", "review", "reject"]
RECOMMENDATIONS: tuple[str, ...] = ("approve", "review", "reject")
