from __future__ import annotations

import pytest
from pydantic import ValidationError

from governed_erp_mcp.matching import (
    BLOCK_FLAGS,
    FLAG_SEVERITY,
    REVIEW_FLAGS,
    MatchConfig,
    pair_lines,
    three_way_match,
)
from governed_erp_mcp.models import MAX_AMOUNT, MAX_LINES, MAX_QUANTITY, MAX_UNIT_PRICE, InvoiceLine, POLine
from governed_erp_mcp.normalize import normalize_invoice_number
from tests.helpers import make_invoice


def run(invoice, erp, approvals, match_config, **kw):
    return three_way_match(invoice, erp, approvals, match_config, **kw)


@pytest.mark.parametrize(
    "line",
    [
        {"quantity": float("inf"), "unit_price": 1},
        {"quantity": 1, "unit_price": float("inf")},
        {"quantity": float("nan"), "unit_price": 1},
        {"quantity": 1e27, "unit_price": 1},
        {"quantity": 1, "unit_price": 1, "amount": float("-inf")},
        {"quantity": 1, "unit_price": 1, "amount": float("nan")},
    ],
)
def test_extracted_numbers_must_be_finite_and_in_range(line):
    # Any of these used to reach the match and crash its Decimal rounding.
    with pytest.raises(ValidationError):
        make_invoice(lines=[line], total=1)


def test_largest_allowed_invoice_still_matches(erp, approvals, match_config):
    line = {"description": "Bulk order", "quantity": MAX_QUANTITY, "unit_price": MAX_UNIT_PRICE}
    result = run(make_invoice(lines=[line] * MAX_LINES, total=MAX_AMOUNT), erp, approvals, match_config)
    assert "TOTAL_MISMATCH" in result.flag_codes
    assert result.requires_controller


def test_severities_are_what_the_spec_says():
    assert {
        "UNKNOWN_VENDOR",
        "VENDOR_ON_HOLD",
        "DUPLICATE_INVOICE",
        "DUPLICATE_PENDING",
        "PO_VENDOR_MISMATCH",
    } == BLOCK_FLAGS
    assert {
        "NO_PO",
        "PO_NOT_FOUND",
        "LINE_NOT_ON_PO",
        "PRICE_VARIANCE",
        "QTY_EXCEEDS_RECEIPT",
        "TOTAL_MISMATCH",
        "BANK_DETAILS_CHANGED",
        "EXTRACTION_MISMATCH",
        "NO_SOURCE_DOCUMENT",
        "VENDOR_NAME_DIFFERS",
        "SPLIT_BILLING",
    } == REVIEW_FLAGS
    assert len(FLAG_SEVERITY) == 16


def test_clean_invoice(erp, approvals, match_config, clean_invoice):
    result = run(clean_invoice, erp, approvals, match_config)
    assert result.status == "clean" and result.flag_codes == []
    assert result.allowed_recommendations == ["approve", "review", "reject"]
    assert result.amount == 2871.00 and not result.requires_controller
    assert result.approver_role == "ap_clerk"
    assert result.pays_to is not None
    assert "V1001" in result.pays_to and "****0093" in result.pays_to
    assert [line.paired_by for line in result.lines] == ["line_number"] * 3


def test_price_variance_over_two_percent(erp, approvals, match_config, clean_invoice):
    inv = clean_invoice.model_copy(deep=True)
    inv.lines[1].unit_price = 69.50  # 68.00 -> 69.50 is +2.21%
    inv.lines[1].amount = 834.00
    inv.total = 2889.00
    result = run(inv, erp, approvals, match_config)
    assert result.flag_codes == ["PRICE_VARIANCE"]
    assert result.status == "review" and result.allowed_recommendations == ["review", "reject"]
    assert result.flags[0].invoice_line == 2
    assert result.lines[1].price_variance_pct == pytest.approx(2.21)


def test_price_within_tolerance_is_clean(erp, approvals, match_config, clean_invoice):
    inv = clean_invoice.model_copy(deep=True)
    inv.lines[1].unit_price = 69.36  # exactly +2.00%
    inv.lines[1].amount = 832.32
    inv.total = 2887.32
    assert run(inv, erp, approvals, match_config).flag_codes == []


def test_qty_exceeds_receipt(erp, approvals, match_config):
    inv = make_invoice(
        vendor_id="V1003",
        vendor_name="Larkspur Packaging Supply",
        invoice_number="LPS-7781",
        po_number="PO000103",
        lines=[
            {
                "line_number": 1,
                "item_id": "PALLET-48X40",
                "description": "Wood pallet",
                "quantity": 100,
                "unit_price": 14.75,
            },
            {
                "line_number": 2,
                "item_id": "WRAP-STR-18",
                "description": "Stretch wrap",
                "quantity": 24,
                "unit_price": 21.50,
            },
        ],
        total=1991.00,
    )
    result = run(inv, erp, approvals, match_config)
    assert result.flag_codes == ["QTY_EXCEEDS_RECEIPT"]
    assert "only 60 received" in result.flags[0].message


def test_resent_billed_invoice_is_duplicate_and_over_receipt(erp, approvals, match_config):
    inv = make_invoice(
        vendor_id="V1004",
        vendor_name="Tallowmere Janitorial Supply",
        invoice_number="tjs - 88412",
        po_number="PO000104",
        lines=[
            {
                "line_number": 1,
                "item_id": "GLOVE-NIT-L",
                "description": "Nitrile gloves",
                "quantity": 30,
                "unit_price": 58.00,
            },
            {"line_number": 2, "item_id": "MOP-HEAD-24", "description": "Mop head", "quantity": 40, "unit_price": 9.25},
        ],
        total=2110.00,
    )
    result = run(inv, erp, approvals, match_config)
    assert result.flag_codes == ["DUPLICATE_INVOICE", "QTY_EXCEEDS_RECEIPT"]
    assert result.status == "blocked" and result.allowed_recommendations == ["reject"]
    assert result.duplicates == ["000301"]


def test_unknown_vendor(erp, approvals, match_config, clean_invoice):
    inv = clean_invoice.model_copy(update={"vendor_id": None, "vendor_name": "Graywick Consulting Group"})
    result = run(inv, erp, approvals, match_config)
    assert result.flag_codes == ["UNKNOWN_VENDOR"]
    assert result.vendor_id is None and result.status == "blocked"


def test_vendor_id_that_does_not_fit_the_name_is_unknown(erp, approvals, match_config, clean_invoice):
    inv = clean_invoice.model_copy(update={"vendor_name": "Office Supply Partners"})
    result = run(inv, erp, approvals, match_config)
    assert result.flag_codes == ["UNKNOWN_VENDOR"]
    assert "Office Supply Partners" in result.flags[0].message


def test_vendor_resolved_by_name_when_id_missing(erp, approvals, match_config, clean_invoice):
    inv = clean_invoice.model_copy(update={"vendor_id": None})
    result = run(inv, erp, approvals, match_config)
    assert result.vendor_id == "V1001" and result.flag_codes == []


def test_vendor_on_hold(erp, approvals, match_config):
    inv = make_invoice(
        vendor_id="V1005",
        vendor_name="Okenfold Fabrication Works",
        invoice_number="OFW-3310",
        po_number="PO000105",
        lines=[
            {"line_number": 1, "item_id": "SHEET-AL-5052", "quantity": 20, "unit_price": 96.00},
            {"line_number": 2, "item_id": "ANGLE-STL-2", "quantity": 15, "unit_price": 38.50},
        ],
        total=2497.50,
    )
    result = run(inv, erp, approvals, match_config)
    assert result.flag_codes == ["VENDOR_ON_HOLD"]
    assert "On Hold" in result.flags[0].message


def test_bank_details_that_differ_are_flagged(erp, approvals, match_config, clean_invoice):
    inv = make_invoice(
        remit_to={"bank_name": "Example Harbor Trust", "routing_number": "965000055", "account_number": "2209987731"}
    )
    result = run(inv, erp, approvals, match_config)
    assert result.flag_codes == ["BANK_DETAILS_CHANGED"]
    message = result.flags[0].message
    assert "2209987731" not in message and "****7731" in message
    assert "555-0101" in message  # Treasury calls the number on file
    assert result.pays_to is not None and "****0093" in result.pays_to  # still pays the vendor record


def test_bank_details_that_match_are_fine(erp, approvals, match_config, clean_invoice):
    same = {"bank_name": "First Example Bank", "routing_number": "961000017", "account_number": "4417820093"}
    assert run(make_invoice(remit_to=same), erp, approvals, match_config).flag_codes == []
    masked = {"routing_number": "****0017", "account_number": "xxxx0093"}
    assert run(make_invoice(remit_to=masked), erp, approvals, match_config).flag_codes == []


def test_total_mismatch(erp, approvals, match_config, clean_invoice):
    result = run(clean_invoice.model_copy(update={"total": 2926.00}), erp, approvals, match_config)
    assert result.flag_codes == ["TOTAL_MISMATCH"]
    assert "2926.00" in result.flags[0].message and "2871.00" in result.flags[0].message
    assert result.amount == 2926.00  # the larger of printed and computed


def test_line_amount_mismatch(erp, approvals, match_config, clean_invoice):
    inv = clean_invoice.model_copy(deep=True)
    inv.lines[2].amount = 365.00
    result = run(inv, erp, approvals, match_config)
    assert result.flag_codes == ["TOTAL_MISMATCH"] and result.flags[0].invoice_line == 3


def test_no_po(erp, approvals, match_config, clean_invoice):
    assert run(clean_invoice.model_copy(update={"po_number": None}), erp, approvals, match_config).flag_codes == [
        "NO_PO"
    ]


def test_po_not_found(erp, approvals, match_config, clean_invoice):
    result = run(clean_invoice.model_copy(update={"po_number": "PO009999"}), erp, approvals, match_config)
    assert result.flag_codes == ["PO_NOT_FOUND"]


def test_po_for_another_vendor(erp, approvals, match_config, clean_invoice):
    result = run(clean_invoice.model_copy(update={"po_number": "PO000102"}), erp, approvals, match_config)
    assert result.flag_codes == ["PO_VENDOR_MISMATCH"] and result.status == "blocked"


def test_line_not_on_po(erp, approvals, match_config, clean_invoice):
    inv = clean_invoice.model_copy(deep=True)
    inv.lines.append(
        InvoiceLine(item_id="STAPLER-HD", description="Heavy duty stapler", quantity=2, unit_price=31.00, amount=62.00)
    )
    inv.total = 2933.00
    result = run(inv, erp, approvals, match_config)
    assert result.flag_codes == ["LINE_NOT_ON_PO"] and result.flags[0].invoice_line == 4


def test_controller_needed_over_threshold(erp, approvals, match_config):
    inv = make_invoice(
        invoice_number="QOS-24190",
        po_number="PO000108",
        lines=[
            {
                "line_number": 1,
                "item_id": "CHAIR-ERG-MESH",
                "description": "Ergonomic mesh task chair",
                "quantity": 24,
                "unit_price": 289.00,
            }
        ],
        total=6936.00,
    )
    result = run(inv, erp, approvals, match_config)
    assert result.flag_codes == [] and result.status == "clean"
    assert result.requires_controller and result.approver_role == "controller"


def test_threshold_is_strictly_over(erp, approvals, clean_invoice):
    config = MatchConfig(controller_threshold_usd=2871.00)
    assert not run(clean_invoice, erp, approvals, config).requires_controller


def test_duplicate_pending_counts_only_earlier_drafts(erp, approvals, match_config, clean_invoice):
    first_match = run(clean_invoice, erp, approvals, match_config)
    first = approvals.create(
        invoice=clean_invoice,
        vendor_id="V1001",
        summary="s",
        recommendation="approve",
        amount=first_match.amount,
        requires_controller=False,
        draft_match=first_match.model_dump(),
        created_by="mcp:ap_agent",
    )
    resend = clean_invoice.model_copy(update={"invoice_number": "qos-24117"})
    second_match = run(resend, erp, approvals, match_config)
    assert second_match.flag_codes == ["DUPLICATE_PENDING"]
    second = approvals.create(
        invoice=resend,
        vendor_id="V1001",
        summary="s",
        recommendation="reject",
        amount=second_match.amount,
        requires_controller=False,
        draft_match=second_match.model_dump(),
        created_by="mcp:ap_agent",
    )
    # Re-checking the original: the later copy does not count, so it can still be approved.
    assert run(clean_invoice, erp, approvals, match_config, pending_before_seq=first.seq).flag_codes == []
    # Re-checking the copy: the original was queued first, so the copy is blocked.
    assert run(resend, erp, approvals, match_config, pending_before_seq=second.seq).flag_codes == ["DUPLICATE_PENDING"]


def test_pairing_falls_back_to_item_id_then_description():
    po_lines = [
        POLine(
            line_number=1,
            item_id="BRG-6204-2RS",
            description="Deep groove ball bearing 6204-2RS",
            ordered_qty=200,
            unit_cost=6.75,
        ),
        POLine(line_number=2, item_id="BELT-V-A42", description="V-belt A42", ordered_qty=50, unit_cost=11.40),
    ]
    invoice_lines = [
        InvoiceLine(line_number=7, item_id="BELT-V-A42", description="belt", quantity=1, unit_price=1),
        InvoiceLine(description="Ball bearing 6204 2RS deep groove", quantity=1, unit_price=1),
    ]
    pairs = pair_lines(invoice_lines, po_lines)
    assert pairs[0][0].line_number == 2 and pairs[0][1] == "item_id"
    assert pairs[1][0].line_number == 1 and pairs[1][1] == "description"


def test_line_number_with_conflicting_item_falls_through():
    po_lines = [
        POLine(line_number=1, item_id="A", description="alpha", ordered_qty=1, unit_cost=1),
        POLine(line_number=2, item_id="B", description="beta", ordered_qty=1, unit_cost=1),
    ]
    pairs = pair_lines([InvoiceLine(line_number=1, item_id="B", quantity=1, unit_price=1)], po_lines)
    assert pairs[0][0].line_number == 2 and pairs[0][1] == "item_id"


@pytest.mark.parametrize(
    "a,b",
    [("TJS-88412", "tjs-88412"), ("TJS-88412", "TJS - 88412"), ("INV 100 23", "inv10023")],
)
def test_invoice_numbers_compare_ignoring_case_and_spaces(a, b):
    assert normalize_invoice_number(a) == normalize_invoice_number(b)


def test_flags_are_deterministic(erp, approvals, match_config, clean_invoice):
    inv = clean_invoice.model_copy(update={"total": 1.00, "po_number": "PO000102"})
    first = run(inv, erp, approvals, match_config).model_dump()
    second = run(inv, erp, approvals, match_config).model_dump()
    assert first == second
    assert first["flag_codes"] == ["PO_VENDOR_MISMATCH", "TOTAL_MISMATCH"]


def test_a_look_alike_vendor_name_needs_a_person(erp, approvals, match_config):
    look_alike = make_invoice(vendor_name="Quilfeather Office Supply Co.")  # one letter off
    result = run(look_alike, erp, approvals, match_config)
    assert result.flag_codes == ["VENDOR_NAME_DIFFERS"] and result.vendor_id == "V1001"
    assert "vendor V1001 'Quillfeather Office Supply'" in result.flags[0].message
    # Without a vendor ID, the name lookup finds the same vendor, and the same flag.
    assert run(look_alike.model_copy(update={"vendor_id": None}), erp, approvals, match_config).flag_codes == [
        "VENDOR_NAME_DIFFERS"
    ]


@pytest.mark.parametrize(
    "name", ["QUILLFEATHER OFFICE SUPPLY CO.", "Quillfeather Office Supply", "Quillfeather Office Supplies Co"]
)
def test_ordinary_name_variants_are_the_same_vendor(erp, approvals, match_config, name):
    assert run(make_invoice(vendor_name=name), erp, approvals, match_config).flag_codes == []
