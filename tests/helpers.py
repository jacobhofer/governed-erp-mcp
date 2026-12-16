"""Shared test helpers."""

from __future__ import annotations

from decimal import Decimal

from governed_erp_mcp.models import Invoice


def _plain(value: float) -> str:
    return format(Decimal(str(value)).normalize(), "f")


def render_document(invoice: Invoice) -> str:
    """Invoice text that prints exactly what the invoice object holds, for drafts made in tests."""
    rows = [invoice.vendor_name, f"Invoice {invoice.invoice_number}"]
    if invoice.po_number:
        rows.append(f"PO {invoice.po_number}")
    for line in invoice.lines:
        amount = f"  {line.amount:,.2f}" if line.amount is not None else ""
        rows.append(
            f"{line.item_id or ''}  {line.description}  {_plain(line.quantity)}  {_plain(line.unit_price)}{amount}"
        )
    rows.append(f"Total {invoice.total:,.2f}")
    remit = invoice.remit_to
    if remit is not None:
        if remit.routing_number:
            rows.append(f"Routing {remit.routing_number}")
        if remit.account_number:
            rows.append(f"Account {remit.account_number}")
    return "\n".join(rows)


def make_invoice(**overrides) -> Invoice:
    """A clean invoice for PO000101 (Quillfeather). Override any field."""
    data = {
        "vendor_id": "V1001",
        "vendor_name": "Quillfeather Office Supply Co.",
        "invoice_number": "QOS-24117",
        "invoice_date": "2026-11-18",
        "po_number": "PO000101",
        "currency": "USD",
        "lines": [
            {
                "line_number": 1,
                "item_id": "PAPER-LTR-CS",
                "description": "Copy paper, letter, 10-ream case",
                "quantity": 40,
                "unit_price": 42.50,
                "amount": 1700.00,
            },
            {
                "line_number": 2,
                "item_id": "TONER-BK-85",
                "description": "Black toner cartridge 85A",
                "quantity": 12,
                "unit_price": 68.00,
                "amount": 816.00,
            },
            {
                "line_number": 3,
                "item_id": "PEN-GEL-BLK",
                "description": "Gel pens, black, box of 12",
                "quantity": 25,
                "unit_price": 14.20,
                "amount": 355.00,
            },
        ],
        "total": 2871.00,
        "remit_to": None,
    }
    data.update(overrides)
    return Invoice.model_validate(data)


def draft(
    services,
    invoice: Invoice,
    recommendation: str = "approve",
    summary: str = "Test draft",
    *,
    document: str | None = None,
) -> str:
    """Queue a draft through the real, audited draft_bill tool function.

    Like the intake, it stores the source document first: render_document(invoice)
    unless a document text is given.
    """
    from governed_erp_mcp.server import audited, make_tools

    document_id = services.documents.add(document if document is not None else render_document(invoice))
    fn = audited(services, "draft_bill", make_tools(services)["draft_bill"][0])
    result = fn(invoice=invoice, summary=summary, recommendation=recommendation, document_id=document_id)
    return result["approval_id"]
