from __future__ import annotations

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from governed_erp_mcp.approvals import SCHEMA, ApprovalStore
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


def test_an_older_queue_gets_the_new_columns(tmp_path: Path):
    old_schema = SCHEMA
    for column in ("    document_id          TEXT,\n", "    bank_hashes_json     TEXT NOT NULL DEFAULT '{}',\n"):
        assert column in old_schema
        old_schema = old_schema.replace(column, "")
    db = tmp_path / "approvals.db"
    old = make_invoice(remit_to={"routing_number": "961000017", "account_number": "4417820093"})
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(old_schema)
        conn.execute(
            "INSERT INTO approval (seq, approval_id, created_at, created_by, status, recommendation, vendor_name,"
            " invoice_number, invoice_number_norm, amount, requires_controller, summary, invoice_json, match_json)"
            " VALUES (1, 'APR-00001', 't', 'mcp:ap_agent', 'pending', 'approve', 'Q', 'QOS-24117', 'QOS-24117',"
            " 2871.0, 0, 's', ?, '{}')",
            (old.model_dump_json(),),
        )
        conn.commit()
    store = ApprovalStore(db)
    record = store.get("APR-00001")
    assert record is not None and record.document_id is None and record.bank_hashes == {}
    assert (
        store.create(
            invoice=make_invoice(invoice_number="N-2"),
            vendor_id="V1001",
            summary="s",
            recommendation="review",
            amount=1.0,
            requires_controller=False,
            draft_match={},
            created_by="t",
            document_id="sha256:" + "0" * 64,
        ).document_id
        == "sha256:" + "0" * 64
    )


KEY_READER = """
import sys
from pathlib import Path
from governed_erp_mcp.sealing import load_key
print(load_key(Path(sys.argv[1])).hex())
"""


def test_processes_starting_together_agree_on_one_key(tmp_path: Path):
    root = Path(__file__).resolve().parents[1]
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", KEY_READER, str(tmp_path / "bank.key")], cwd=root, stdout=subprocess.PIPE, text=True
        )
        for _ in range(6)
    ]
    keys = {proc.communicate(timeout=120)[0].strip() for proc in procs}
    assert len(keys) == 1 and len(keys.pop()) == 64
