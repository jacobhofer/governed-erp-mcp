"""Shared test helpers."""

from __future__ import annotations

from governed_erp_mcp.models import Invoice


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


def draft(services, invoice: Invoice, recommendation: str = "approve", summary: str = "Test draft") -> str:
    """Queue a draft through the real, audited draft_bill tool function."""
    from governed_erp_mcp.server import audited, make_tools

    fn = audited(services, "draft_bill", make_tools(services)["draft_bill"][0])
    return fn(invoice=invoice, summary=summary, recommendation=recommendation)["approval_id"]
