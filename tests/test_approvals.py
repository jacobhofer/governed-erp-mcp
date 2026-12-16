from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from governed_erp_mcp.approvals import ApprovalStore
from tests.helpers import make_invoice

WRITER = """
import sys
from governed_erp_mcp.approvals import ApprovalStore
from tests.helpers import make_invoice
store = ApprovalStore(sys.argv[1])
for i in range(int(sys.argv[3])):
    inv = make_invoice(invoice_number=f"W{sys.argv[2]}-{i}")
    store.create(invoice=inv, vendor_id="V1001", summary="parallel", recommendation="review", amount=1.0,
                 requires_controller=False, draft_match={"flag_codes": []}, created_by="writer-" + sys.argv[2])
"""


def test_ids_are_sequential(approvals):
    ids = [
        approvals.create(
            invoice=make_invoice(invoice_number=f"N-{i}"),
            vendor_id="V1001",
            summary="s",
            recommendation="review",
            amount=1.0,
            requires_controller=False,
            draft_match={},
            created_by="t",
        ).approval_id
        for i in range(3)
    ]
    assert ids == ["APR-00001", "APR-00002", "APR-00003"]


def test_parallel_servers_never_collide(tmp_path: Path):
    db = tmp_path / "approvals.db"
    ApprovalStore(db)
    root = Path(__file__).resolve().parents[1]
    procs = [subprocess.Popen([sys.executable, "-c", WRITER, str(db), str(w), "20"], cwd=root) for w in range(5)]
    for proc in procs:
        assert proc.wait(timeout=180) == 0
    records = ApprovalStore(db).list_approvals(status="all", limit=1000)
    ids = [r.approval_id for r in records]
    assert len(ids) == 100
    assert len(set(ids)) == 100
    assert ids == [f"APR-{n:05d}" for n in range(1, 101)]


def test_pending_duplicates_respects_order(approvals):
    for _ in range(3):
        approvals.create(
            invoice=make_invoice(),
            vendor_id="V1001",
            summary="s",
            recommendation="review",
            amount=1.0,
            requires_controller=False,
            draft_match={},
            created_by="t",
        )
    assert [r.seq for r in approvals.pending_duplicates("V1001", "qos-24117")] == [1, 2, 3]
    assert [r.seq for r in approvals.pending_duplicates("V1001", "QOS - 24117", before_seq=3)] == [1, 2]
    assert approvals.pending_duplicates("V1001", "QOS-24117", before_seq=1) == []
