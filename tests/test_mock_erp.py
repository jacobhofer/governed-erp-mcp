from __future__ import annotations

import pytest
from pydantic import ValidationError

from governed_erp_mcp.erp import ERPError
from governed_erp_mcp.erp.seed import seed_mock_erp
from governed_erp_mcp.models import BillLine, NewBill


def test_seed_shape(erp):
    ids = ["V1001", "V1002", "V1003", "V1004", "V1005", "V1006"]
    vendors = [erp.get_vendor(i) for i in ids]
    assert all(vendors)
    assert [v.vendor_id for v in vendors if v.on_hold] == ["V1005"]
    pos = [erp.get_purchase_order(f"PO{i:06d}") for i in range(101, 112)]
    assert all(pos)
    assert len(pos[-1].lines) == 30  # the long-invoice case
    assert erp.get_purchase_order("PO000199") is None


def test_routing_numbers_are_fake(erp):
    for i in range(1, 7):
        vendor = erp.get_vendor(f"V100{i}")
        assert vendor.bank.routing_number.startswith("9")


def test_partial_receipt(erp):
    po = erp.get_purchase_order("PO000103")
    pallets = po.lines[0]
    assert (pallets.ordered_qty, pallets.received_qty, pallets.billed_qty) == (100, 60, 0)
    assert pallets.open_to_bill == 60


def test_receipts_in_two_deliveries_add_up(erp):
    po = erp.get_purchase_order("PO000102")
    assert po.lines[0].received_qty == 200


def test_already_billed_po(erp):
    po = erp.get_purchase_order("PO000104")
    assert all(line.billed_qty == line.received_qty for line in po.lines)
    bills = erp.find_bills(vendor_id="V1004")
    assert [b.vendor_ref for b in bills] == ["TJS-88412"]


def test_find_bills_ignores_case_and_spaces(erp):
    assert [b.ref_nbr for b in erp.find_bills(vendor_ref="tjs - 88412")] == ["000301"]
    assert [b.ref_nbr for b in erp.find_bills(vendor_ref="TJS 88412")] == []  # dash still matters
    assert [b.ref_nbr for b in erp.find_bills(po_number="po000104")] == ["000301"]


def test_find_vendors_is_fuzzy(erp):
    ranked = erp.find_vendors("QUILLFEATHER OFFICE SUPPLY CO.")
    assert ranked[0][1].vendor_id == "V1001" and ranked[0][0] == 1.0
    assert erp.find_vendors("V1003")[0][1].vendor_id == "V1003"
    assert erp.find_vendors("Graywick Consulting Group") == []


def test_create_bill_updates_billed_qty_and_holds(erp):
    bill = erp.create_bill(
        NewBill(
            vendor_id="V1003",
            vendor_ref="LPS-7781",
            description="test",
            lines=[BillLine(po_number="PO000103", po_line=1, quantity=60, unit_cost=14.75)],
        )
    )
    assert bill.ref_nbr == "000302"
    assert bill.hold and bill.status == "On Hold"
    assert bill.amount == 885.00
    assert erp.get_purchase_order("PO000103").lines[0].billed_qty == 60


def test_new_bill_has_no_way_to_set_bank_details():
    with pytest.raises(ValidationError, match="remit_to"):
        NewBill.model_validate(
            {
                "vendor_id": "V1001",
                "vendor_ref": "X",
                "lines": [{"quantity": 1, "unit_cost": 1}],
                "remit_to": {"routing_number": "966000062", "account_number": "9901234418"},
            }
        )


def test_create_bill_rejects_unknown_po_line(erp):
    with pytest.raises(ERPError, match="does not exist"):
        erp.create_bill(
            NewBill(
                vendor_id="V1001",
                vendor_ref="X",
                lines=[BillLine(po_number="PO000101", po_line=9, quantity=1, unit_cost=1)],
            )
        )


def test_seed_refuses_to_overwrite(settings, erp):
    with pytest.raises(FileExistsError):
        seed_mock_erp(settings.erp_db)
    seed_mock_erp(settings.erp_db, force=True)
