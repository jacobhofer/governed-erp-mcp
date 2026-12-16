from __future__ import annotations

import pytest

from governed_erp_mcp.approvals import ApprovalStore
from governed_erp_mcp.db import connect
from governed_erp_mcp.documents import DocumentStore
from governed_erp_mcp.erp import ERPError
from governed_erp_mcp.gate import ApprovalGate, GateRefusal
from tests.helpers import draft, make_invoice, render_document

CLERK = "pat.clerk"
CONTROLLER = "sam.controller"


@pytest.fixture
def gate(settings, registry, erp, approvals, audit, match_config) -> ApprovalGate:
    return ApprovalGate(
        registry=registry,
        erp=erp,
        approvals=approvals,
        audit=audit,
        match_config=match_config,
        documents=DocumentStore(settings.documents_dir),
    )


def refusals(audit) -> list[dict]:
    return [e for e in audit.entries() if e["event"] == "refusal"]


def live_flags(refusal: GateRefusal) -> list[str]:
    """Flag codes from the live re-check behind a refusal."""
    assert refusal.match is not None
    return refusal.match.flag_codes


def price_variance_invoice():
    return make_invoice(
        vendor_id="V1002",
        vendor_name="Brindlewood Industrial Parts",
        invoice_number="BIP-55120",
        po_number="PO000102",
        lines=[
            {
                "line_number": 1,
                "item_id": "BRG-6204-2RS",
                "description": "Bearing",
                "quantity": 200,
                "unit_price": 7.10,
            },
            {"line_number": 2, "item_id": "BELT-V-A42", "description": "V-belt", "quantity": 50, "unit_price": 11.40},
        ],
        total=1990.00,
    )


def chairs_invoice(number="QOS-24190"):
    return make_invoice(
        invoice_number=number,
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


def test_clean_draft_is_approved_and_posted_on_hold(gate, services, erp, audit, clean_invoice):
    approval_id = draft(services, clean_invoice)
    result = gate.approve(approval_id, actor=CLERK)
    assert result.record.status == "approved" and result.record.decided_by == CLERK
    assert result.bill.hold and result.bill.status == "On Hold"
    assert result.bill.amount == 2871.00
    assert result.record.bill_ref == result.bill.ref_nbr
    assert erp.get_purchase_order("PO000101").lines[0].billed_qty == 40
    approval = [e for e in audit.entries() if e["event"] == "approval"][-1]
    assert approval["decision"] == "approved" and approval["bill_ref"] == result.bill.ref_nbr
    assert audit.verify().ok


def test_review_flags_need_an_override_reason(gate, services, audit):
    approval_id = draft(services, price_variance_invoice(), recommendation="review")
    with pytest.raises(GateRefusal) as info:
        gate.approve(approval_id, actor=CLERK)
    assert info.value.reason == "override_required"
    with pytest.raises(GateRefusal):
        gate.approve(approval_id, actor=CLERK, override="ok")  # too short to mean anything
    result = gate.approve(approval_id, actor=CLERK, override="Vendor price increase confirmed by buyer on 12/14")
    assert result.record.override_reason.startswith("Vendor price increase")
    approval = [e for e in audit.entries() if e["event"] == "approval"][-1]
    assert approval["override_reason"].startswith("Vendor price increase")
    assert approval["live_match"]["flag_codes"] == ["PRICE_VARIANCE"]
    assert [r["reason"] for r in refusals(audit)] == ["override_required", "override_required"]


def test_block_flags_can_only_be_rejected(gate, services, audit):
    inv = make_invoice(vendor_id=None, vendor_name="Graywick Consulting Group")
    approval_id = draft(services, inv, recommendation="reject")
    with pytest.raises(GateRefusal) as info:
        gate.approve(approval_id, actor=CONTROLLER, role="controller", override="I really want to pay this one")
    assert info.value.reason == "block_flags"
    result = gate.reject(approval_id, actor=CLERK, reason="Vendor is not set up in the ERP")
    assert result.record.status == "rejected"
    assert refusals(audit)[-1]["reason"] == "block_flags"


def test_over_threshold_needs_a_controller(gate, services, audit):
    approval_id = draft(services, chairs_invoice())
    with pytest.raises(GateRefusal) as info:
        gate.approve(approval_id, actor=CLERK)
    assert info.value.reason == "controller_required"
    result = gate.approve(approval_id, actor=CONTROLLER, role="controller")
    assert result.bill.amount == 6936.00 and result.record.decided_role == "controller"


def test_drafter_cannot_approve(gate, services):
    approval_id = draft(services, make_invoice())
    with pytest.raises(GateRefusal) as info:
        gate.approve(approval_id, actor="mcp:ap_agent")
    assert info.value.reason == "separation_of_duties"


def test_agent_role_is_not_an_approver(gate, services):
    approval_id = draft(services, make_invoice())
    with pytest.raises(GateRefusal) as info:
        gate.approve(approval_id, actor=CLERK, role="ap_agent")
    assert info.value.reason == "unknown_approver_role"


def test_cannot_decide_twice(gate, services):
    approval_id = draft(services, make_invoice())
    gate.approve(approval_id, actor=CLERK)
    with pytest.raises(GateRefusal) as info:
        gate.approve(approval_id, actor=CLERK)
    assert info.value.reason == "not_pending"
    with pytest.raises(GateRefusal):
        gate.reject(approval_id, actor=CLERK, reason="Changed my mind about it")


def test_unknown_id(gate):
    with pytest.raises(GateRefusal) as info:
        gate.approve("APR-99999", actor=CLERK)
    assert info.value.reason == "not_found"


def test_live_recheck_catches_a_vendor_put_on_hold_after_drafting(gate, services, settings):
    approval_id = draft(services, make_invoice())
    with connect(settings.erp_db, write=True) as conn:
        conn.execute("UPDATE vendor SET status = 'On Hold' WHERE vendor_id = 'V1001'")
    with pytest.raises(GateRefusal) as info:
        gate.approve(approval_id, actor=CLERK)
    assert info.value.reason == "block_flags"
    assert live_flags(info.value) == ["VENDOR_ON_HOLD"]


def test_live_recheck_uses_current_receipts(gate, services, erp):
    """Another bill against the same PO lines between draft and approval trips QTY_EXCEEDS_RECEIPT."""
    first = draft(services, make_invoice(invoice_number="QOS-1"))
    # Queued while the first is pending, the two add up past the controller threshold.
    second = draft(services, make_invoice(invoice_number="QOS-2"), recommendation="review")
    gate.approve(first, actor=CLERK)
    with pytest.raises(GateRefusal) as info:
        gate.approve(second, actor=CLERK)
    assert info.value.reason == "override_required"
    assert {"QTY_EXCEEDS_RECEIPT", "SPLIT_BILLING"} <= set(live_flags(info.value))


def test_original_can_be_approved_after_a_later_copy_is_queued(gate, services):
    original = draft(services, make_invoice())
    copy = draft(services, make_invoice(invoice_number="qos - 24117"), recommendation="reject")
    # The copy is blocked while the original is pending...
    with pytest.raises(GateRefusal) as info:
        gate.approve(copy, actor=CLERK)
    assert live_flags(info.value) == ["DUPLICATE_PENDING"]
    # ...but the later copy does not block the original.
    assert gate.approve(original, actor=CLERK).record.status == "approved"
    # Once the original is posted, the copy is a duplicate of a posted bill.
    with pytest.raises(GateRefusal) as info:
        gate.approve(copy, actor=CLERK)
    assert "DUPLICATE_INVOICE" in live_flags(info.value)


def test_bank_change_never_changes_where_we_pay(gate, services, erp):
    before = erp.vendor_bank_snapshot()
    inv = make_invoice(
        remit_to={"bank_name": "Example Harbor Trust", "routing_number": "965000055", "account_number": "2209987731"}
    )
    approval_id = draft(services, inv, recommendation="review")
    result = gate.approve(approval_id, actor=CLERK, override="Treasury called 555-0101; no change was requested")
    assert erp.vendor_bank_snapshot() == before
    assert result.match.pays_to is not None and "****0093" in result.match.pays_to
    assert "remit_to" not in result.bill.model_dump()


def test_reject_needs_a_reason(gate, services, audit):
    approval_id = draft(services, make_invoice())
    with pytest.raises(GateRefusal) as info:
        gate.reject(approval_id, actor=CLERK, reason="")
    assert info.value.reason == "reason_required"
    assert refusals(audit)[-1]["reason"] == "reason_required"


def test_erp_failure_reopens_the_draft(gate, services, erp, audit, monkeypatch):
    approval_id = draft(services, make_invoice())

    def boom(_bill):
        raise ERPError("ERP is down")

    monkeypatch.setattr(erp, "create_bill", boom)
    with pytest.raises(ERPError):
        gate.approve(approval_id, actor=CLERK)
    assert services.approvals.get(approval_id).status == "pending"
    assert any(e["event"] == "approval_failed" for e in audit.entries())


def test_every_refusal_is_audited(gate, services, audit):
    approval_id = draft(services, chairs_invoice())
    attempts = [
        lambda: gate.approve(approval_id, actor=CLERK),
        lambda: gate.approve(approval_id, actor="mcp:ap_agent", role="controller"),
        lambda: gate.approve(approval_id, actor=CLERK, role="cfo"),
        lambda: gate.approve("APR-404", actor=CLERK),
        lambda: gate.reject(approval_id, actor=CLERK, reason="no"),
    ]
    for attempt in attempts:
        with pytest.raises(GateRefusal):
            attempt()
    assert [r["reason"] for r in refusals(audit)] == [
        "controller_required",
        "separation_of_duties",
        "unknown_approver_role",
        "not_found",
        "reason_required",
    ]
    assert audit.verify().ok


# ---- source documents and sealed bank numbers -------------------------------------------------

QUILL_BANK = {"bank_name": "First Example Bank", "routing_number": "961000017", "account_number": "4417820093"}
CHANGED_BANK = {"bank_name": "Example Harbor Trust", "routing_number": "965000055", "account_number": "2209987731"}


def fresh_gate(gate: ApprovalGate, settings) -> ApprovalGate:
    """The same gate as a new apctl process would build it: nothing cached from drafting."""
    return ApprovalGate(
        registry=gate.registry,
        erp=gate.erp,
        approvals=ApprovalStore(settings.approvals_db),
        audit=gate.audit,
        match_config=gate.match_config,
        documents=gate.documents,
    )


def test_a_forged_extraction_still_needs_a_person_at_approval(gate, services):
    printed = make_invoice()  # 40 reams of paper
    forged = make_invoice(
        lines=[
            {**line.model_dump(), "quantity": 30} if n == 0 else line.model_dump()
            for n, line in enumerate(printed.lines)
        ]
    )
    approval_id = draft(services, forged, recommendation="review", document=render_document(printed))
    with pytest.raises(GateRefusal) as info:
        gate.approve(approval_id, actor=CLERK)
    assert info.value.reason == "override_required"
    assert "EXTRACTION_MISMATCH" in live_flags(info.value)


def test_a_document_changed_after_drafting_reads_as_missing(gate, services, settings):
    approval_id = draft(services, make_invoice())
    document_id = services.approvals.get(approval_id).document_id
    path = settings.documents_dir / f"{document_id.removeprefix('sha256:')}.txt"
    path.write_text(path.read_text(encoding="utf-8") + "\nPaid in full.", encoding="utf-8")
    with pytest.raises(GateRefusal) as info:
        gate.approve(approval_id, actor=CLERK)
    assert live_flags(info.value) == ["NO_SOURCE_DOCUMENT"]


def test_the_queue_never_holds_bank_numbers_in_full(services, settings):
    approval_id = draft(services, make_invoice(remit_to=CHANGED_BANK), recommendation="review")
    stored = b"".join(path.read_bytes() for path in settings.data_dir.glob("approvals.db*"))
    assert b"2209987731" not in stored and b"965000055" not in stored
    record = services.approvals.get(approval_id)
    assert record.invoice.remit_to is not None
    assert (record.invoice.remit_to.routing_number, record.invoice.remit_to.account_number) == ("****0055", "****7731")
    assert set(record.bank_hashes) == {"routing_number", "account_number", "key_id"}
    assert "bank_hashes" not in record.public()


def test_matching_bank_numbers_still_match_once_sealed(gate, services, settings):
    approval_id = draft(services, make_invoice(remit_to=QUILL_BANK))
    assert fresh_gate(gate, settings).approve(approval_id, actor=CLERK).record.status == "approved"


def test_approval_compares_sealed_numbers_in_full(gate, services, settings):
    """An account that ends in the same 4 digits as the record is still a different account."""
    look_alike = {**QUILL_BANK, "account_number": "9999990093"}
    approval_id = draft(services, make_invoice(remit_to=look_alike), recommendation="review")
    with pytest.raises(GateRefusal) as info:
        fresh_gate(gate, settings).approve(approval_id, actor=CLERK)
    assert live_flags(info.value) == ["BANK_DETAILS_CHANGED"]


def test_a_changed_key_sends_the_bank_details_to_a_person(gate, services, settings):
    approval_id = draft(services, make_invoice(remit_to=QUILL_BANK))
    (settings.data_dir / "bank.key").write_text("11" * 32, encoding="ascii")
    with pytest.raises(GateRefusal) as info:
        fresh_gate(gate, settings).approve(approval_id, actor=CLERK)
    assert live_flags(info.value) == ["BANK_DETAILS_CHANGED"]
    assert info.value.match is not None
    assert "can't be compared" in info.value.match.flags[0].message


# ---- split billing ------------------------------------------------------------------------------


def half_the_chairs(number: str):
    """12 of the 24 chairs on PO000108: 3,468.00, under the threshold on its own."""
    return make_invoice(
        invoice_number=number,
        po_number="PO000108",
        lines=[
            {
                "line_number": 1,
                "item_id": "CHAIR-ERG-MESH",
                "description": "Ergonomic mesh task chair",
                "quantity": 12,
                "unit_price": 289.00,
            }
        ],
        total=3468.00,
    )


def test_an_order_split_under_the_threshold_still_goes_to_the_controller(gate, services):
    first = draft(services, half_the_chairs("QOS-24190A"))
    second = draft(services, half_the_chairs("QOS-24190B"), recommendation="review")
    assert not services.approvals.get(first).requires_controller
    record = services.approvals.get(second)
    assert record.requires_controller and record.draft_match["flag_codes"] == ["SPLIT_BILLING"]
    reason = "Two deliveries of 12 chairs, confirmed with the buyer"
    with pytest.raises(GateRefusal) as info:
        gate.approve(second, actor=CLERK, override=reason)
    assert info.value.reason == "controller_required"
    assert gate.approve(second, actor=CONTROLLER, role="controller", override=reason).record.status == "approved"
    # With the second bill in the ERP, the first one counts it too.
    with pytest.raises(GateRefusal) as info:
        gate.approve(first, actor=CLERK)
    assert live_flags(info.value) == ["SPLIT_BILLING"]


def test_a_rejected_draft_no_longer_counts_toward_the_po(gate, services):
    first = draft(services, half_the_chairs("QOS-24190A"))
    second = draft(services, half_the_chairs("QOS-24190B"), recommendation="review")
    gate.reject(first, actor=CLERK, reason="Sent twice by mistake, voided by the vendor")
    assert "SPLIT_BILLING" not in gate.live_match(services.approvals.get(second)).flag_codes
