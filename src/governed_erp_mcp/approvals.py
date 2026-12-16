"""The approval queue: draft bills waiting for a person.

draft_bill (the only write tool) adds a pending row here and nothing else.
Approving or rejecting happens in apctl, which is not exposed over MCP.

Approval IDs come from one INSERT ... SELECT ... RETURNING statement. SQLite
takes the write lock before the SELECT reads MAX(seq), so two servers drafting
at the same moment cannot read the same number, and approval_id is UNIQUE as a
second line of defense.

Bank numbers printed on an invoice are stored as the last 4 digits plus a keyed
hash (see sealing.py), never in full. Each draft also keeps the ID of the source
document it was extracted from, so approval can check the extraction again.

A high-risk draft can get a second opinion: the intake workflow asks a model to
re-read the invoice after the draft is queued and records its concerns here. The
approval gate waits for it, and approving over its concerns needs an override.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from governed_erp_mcp.audit import utc_now
from governed_erp_mcp.db import connect
from governed_erp_mcp.masking import mask
from governed_erp_mcp.models import Invoice
from governed_erp_mcp.normalize import normalize_invoice_number
from governed_erp_mcp.sealing import BankComparer, compare_printed_bank, load_key, seal_invoice, sealed_comparer

ApprovalStatus = Literal["pending", "approved", "rejected"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS approval (
    seq                  INTEGER PRIMARY KEY,
    approval_id          TEXT NOT NULL UNIQUE,
    created_at           TEXT NOT NULL,
    created_by           TEXT NOT NULL,
    status               TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
    recommendation       TEXT NOT NULL CHECK (recommendation IN ('approve', 'review', 'reject')),
    vendor_id            TEXT,
    vendor_name          TEXT NOT NULL,
    invoice_number       TEXT NOT NULL,
    invoice_number_norm  TEXT NOT NULL,
    po_number            TEXT,
    amount               REAL NOT NULL,
    requires_controller  INTEGER NOT NULL,
    summary              TEXT NOT NULL,
    invoice_json         TEXT NOT NULL,
    match_json           TEXT NOT NULL,
    document_id          TEXT,
    bank_hashes_json     TEXT NOT NULL DEFAULT '{}',
    decided_at           TEXT,
    decided_by           TEXT,
    decided_role         TEXT,
    decision_note        TEXT,
    override_reason      TEXT,
    bill_ref             TEXT
);
CREATE INDEX IF NOT EXISTS ix_approval_dupe ON approval (vendor_id, invoice_number_norm, status);
CREATE TABLE IF NOT EXISTS second_opinion (
    approval_id    TEXT PRIMARY KEY REFERENCES approval (approval_id),
    status         TEXT NOT NULL CHECK (status IN ('running', 'done', 'failed')),
    model          TEXT NOT NULL,
    reasons_json   TEXT NOT NULL,
    concerns_json  TEXT NOT NULL DEFAULT '[]',
    error          TEXT,
    requested_at   TEXT NOT NULL,
    requested_by   TEXT NOT NULL,
    finished_at    TEXT
);
"""

# Columns added after the first release, so an existing queue gets them on open.
_ADDED_COLUMNS = {
    "document_id": "TEXT",
    "bank_hashes_json": "TEXT NOT NULL DEFAULT '{}'",
}


class ApprovalStateError(RuntimeError):
    """The approval is missing or no longer pending."""


class SecondOpinion(BaseModel):
    """A model's re-read of a high-risk draft, for the person who decides it."""

    approval_id: str
    status: Literal["running", "done", "failed"]
    model: str
    reasons: list[str]
    concerns: list[str] = Field(default_factory=list)
    error: str | None = None
    requested_at: str
    requested_by: str
    finished_at: str | None = None


class ApprovalRecord(BaseModel):
    approval_id: str
    seq: int
    created_at: str
    created_by: str
    status: ApprovalStatus
    recommendation: str
    vendor_id: str | None
    vendor_name: str
    invoice_number: str
    invoice_number_norm: str
    po_number: str | None
    amount: float
    requires_controller: bool
    summary: str
    invoice: Invoice
    draft_match: dict[str, Any]
    document_id: str | None = None
    bank_hashes: dict[str, str] = Field(default_factory=dict)
    decided_at: str | None = None
    decided_by: str | None = None
    decided_role: str | None = None
    decision_note: str | None = None
    override_reason: str | None = None
    bill_ref: str | None = None

    def public(self) -> dict[str, Any]:
        return mask(self.model_dump(exclude={"bank_hashes"}))

    def brief(self) -> dict[str, Any]:
        """Short form for find_bills."""
        return mask(
            {
                "source": "approval_queue",
                "approval_id": self.approval_id,
                "status": self.status,
                "recommendation": self.recommendation,
                "vendor_id": self.vendor_id,
                "vendor_ref": self.invoice_number,
                "po_number": self.po_number,
                "amount": self.amount,
                "created_at": self.created_at,
                "bill_ref": self.bill_ref,
            }
        )


def _opinion(row: sqlite3.Row) -> SecondOpinion:
    return SecondOpinion(
        approval_id=row["approval_id"],
        status=row["status"],
        model=row["model"],
        reasons=json.loads(row["reasons_json"]),
        concerns=json.loads(row["concerns_json"]),
        error=row["error"],
        requested_at=row["requested_at"],
        requested_by=row["requested_by"],
        finished_at=row["finished_at"],
    )


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {row["name"] for row in conn.execute("PRAGMA table_info(approval)")}


def _record(row: sqlite3.Row) -> ApprovalRecord:
    return ApprovalRecord(
        approval_id=row["approval_id"],
        seq=row["seq"],
        created_at=row["created_at"],
        created_by=row["created_by"],
        status=row["status"],
        recommendation=row["recommendation"],
        vendor_id=row["vendor_id"],
        vendor_name=row["vendor_name"],
        invoice_number=row["invoice_number"],
        invoice_number_norm=row["invoice_number_norm"],
        po_number=row["po_number"],
        amount=row["amount"],
        requires_controller=bool(row["requires_controller"]),
        summary=row["summary"],
        invoice=Invoice.model_validate_json(row["invoice_json"]),
        draft_match=json.loads(row["match_json"]),
        document_id=row["document_id"],
        bank_hashes=json.loads(row["bank_hashes_json"] or "{}"),
        decided_at=row["decided_at"],
        decided_by=row["decided_by"],
        decided_role=row["decided_role"],
        decision_note=row["decision_note"],
        override_reason=row["override_reason"],
        bill_ref=row["bill_ref"],
    )


class ApprovalStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.key_path = self.db_path.with_name("bank.key")
        self._bank_key: bytes | None = None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with connect(self.db_path) as conn:
            conn.executescript(SCHEMA)
            missing = _ADDED_COLUMNS.keys() - _columns(conn)
        if missing:
            with connect(self.db_path, write=True) as conn:  # check again under the write lock
                for column in sorted(_ADDED_COLUMNS.keys() - _columns(conn)):
                    conn.execute(f"ALTER TABLE approval ADD COLUMN {column} {_ADDED_COLUMNS[column]}")

    @property
    def bank_key(self) -> bytes:
        """The key that seals bank numbers, loaded (or created) on first use."""
        if self._bank_key is None:
            self._bank_key = load_key(self.key_path)
        return self._bank_key

    def comparer(self, record: ApprovalRecord) -> BankComparer:
        """How the live re-check compares this draft's printed bank numbers with the vendor record."""
        return sealed_comparer(record.bank_hashes, self.bank_key) if record.bank_hashes else compare_printed_bank

    def create(
        self,
        *,
        invoice: Invoice,
        vendor_id: str | None,
        summary: str,
        recommendation: str,
        amount: float,
        requires_controller: bool,
        draft_match: dict[str, Any],
        created_by: str,
        document_id: str | None = None,
    ) -> ApprovalRecord:
        stored, bank_hashes = invoice, {}
        if invoice.remit_to is not None and not invoice.remit_to.is_empty():
            stored, bank_hashes = seal_invoice(invoice, self.bank_key)
        with connect(self.db_path) as conn:
            # One statement: the write lock is taken before MAX(seq) is read.
            rows = conn.execute(
                """
                INSERT INTO approval (
                    seq, approval_id, created_at, created_by, status, recommendation,
                    vendor_id, vendor_name, invoice_number, invoice_number_norm, po_number,
                    amount, requires_controller, summary, invoice_json, match_json,
                    document_id, bank_hashes_json)
                SELECT next.n, printf('APR-%05d', next.n), ?, ?, 'pending', ?,
                       ?, ?, ?, ?, ?,
                       ?, ?, ?, ?, ?,
                       ?, ?
                FROM (SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM approval) AS next
                RETURNING approval_id
                """,
                (
                    utc_now(),
                    created_by,
                    recommendation,
                    vendor_id,
                    invoice.vendor_name,
                    invoice.invoice_number,
                    normalize_invoice_number(invoice.invoice_number),
                    invoice.po_number,
                    amount,
                    int(requires_controller),
                    summary,
                    stored.model_dump_json(),
                    json.dumps(draft_match, default=str),
                    document_id,
                    json.dumps(bank_hashes),
                ),
            ).fetchall()
        return self._require(rows[0]["approval_id"])

    def get(self, approval_id: str) -> ApprovalRecord | None:
        with connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM approval WHERE UPPER(approval_id) = UPPER(?)", (approval_id.strip(),)
            ).fetchone()
        return _record(row) if row else None

    def _require(self, approval_id: str) -> ApprovalRecord:
        record = self.get(approval_id)
        if record is None:
            raise ApprovalStateError(f"{approval_id} was not found")
        return record

    def list_approvals(self, status: str | None = None, limit: int = 200) -> list[ApprovalRecord]:
        sql, params = "SELECT * FROM approval", []
        if status and status != "all":
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY seq LIMIT ?"
        params.append(limit)
        with connect(self.db_path) as conn:
            return [_record(row) for row in conn.execute(sql, params).fetchall()]

    def find(
        self,
        *,
        vendor_id: str | None = None,
        invoice_number: str | None = None,
        po_number: str | None = None,
        statuses: tuple[str, ...] = ("pending",),
        limit: int = 50,
    ) -> list[ApprovalRecord]:
        where = [f"status IN ({', '.join('?' for _ in statuses)})"]
        params: list[object] = list(statuses)
        if vendor_id:
            where.append("UPPER(vendor_id) = UPPER(?)")
            params.append(vendor_id.strip())
        if invoice_number:
            where.append("invoice_number_norm = ?")
            params.append(normalize_invoice_number(invoice_number))
        if po_number:
            where.append("UPPER(po_number) = UPPER(?)")
            params.append(po_number.strip())
        params.append(limit)
        # Only the fixed clauses above go into the SQL text; every value is a ? parameter.
        sql = f"SELECT * FROM approval WHERE {' AND '.join(where)} ORDER BY seq LIMIT ?"  # noqa: S608
        with connect(self.db_path) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_record(row) for row in rows]

    def pending_duplicates(
        self, vendor_id: str, invoice_number: str, *, before_seq: int | None = None
    ) -> list[ApprovalRecord]:
        """Pending drafts of the same invoice. With before_seq, only drafts queued earlier count."""
        sql = (
            "SELECT * FROM approval WHERE status = 'pending' AND UPPER(vendor_id) = UPPER(?)"
            " AND invoice_number_norm = ?"
        )
        params: list[object] = [vendor_id, normalize_invoice_number(invoice_number)]
        if before_seq is not None:
            sql += " AND seq < ?"
            params.append(before_seq)
        with connect(self.db_path) as conn:
            return [_record(row) for row in conn.execute(sql + " ORDER BY seq", params).fetchall()]

    def pending_for_po(self, po_number: str, *, before_seq: int | None = None) -> list[ApprovalRecord]:
        """Pending drafts against a PO. With before_seq, only drafts queued earlier count."""
        sql = "SELECT * FROM approval WHERE status = 'pending' AND UPPER(po_number) = UPPER(?)"
        params: list[object] = [po_number.strip()]
        if before_seq is not None:
            sql += " AND seq < ?"
            params.append(before_seq)
        with connect(self.db_path) as conn:
            return [_record(row) for row in conn.execute(sql + " ORDER BY seq", params).fetchall()]

    def decide(
        self,
        approval_id: str,
        *,
        status: Literal["approved", "rejected"],
        decided_by: str,
        decided_role: str,
        note: str | None = None,
        override_reason: str | None = None,
        bill_ref: str | None = None,
    ) -> ApprovalRecord:
        with connect(self.db_path) as conn:
            cur = conn.execute(
                """
                UPDATE approval
                   SET status = ?, decided_at = ?, decided_by = ?, decided_role = ?,
                       decision_note = ?, override_reason = ?, bill_ref = ?
                 WHERE UPPER(approval_id) = UPPER(?) AND status = 'pending'
                """,
                (status, utc_now(), decided_by, decided_role, note, override_reason, bill_ref, approval_id),
            )
            if cur.rowcount != 1:
                raise ApprovalStateError(f"{approval_id} is not pending")
        return self._require(approval_id)

    def set_bill_ref(self, approval_id: str, bill_ref: str) -> ApprovalRecord:
        with connect(self.db_path) as conn:
            conn.execute(
                "UPDATE approval SET bill_ref = ? WHERE UPPER(approval_id) = UPPER(?) AND status = 'approved'",
                (bill_ref, approval_id),
            )
        return self._require(approval_id)

    def request_second_opinion(
        self, approval_id: str, *, model: str, reasons: list[str], requested_by: str
    ) -> SecondOpinion:
        """Record that a model is re-reading this draft. The gate won't approve it until that's done."""
        approval_id = self._require(approval_id).approval_id
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO second_opinion (approval_id, status, model, reasons_json, requested_at, requested_by) "
                "VALUES (?, 'running', ?, ?, ?, ?)",
                (approval_id, model, json.dumps(reasons), utc_now(), requested_by),
            )
        return self._require_opinion(approval_id)

    def finish_second_opinion(
        self, approval_id: str, *, concerns: list[str] | None = None, error: str | None = None
    ) -> SecondOpinion:
        """Record the concerns, or why there are none. Bank numbers in them are masked."""
        with connect(self.db_path) as conn:
            cur = conn.execute(
                "UPDATE second_opinion SET status = ?, concerns_json = ?, error = ?, finished_at = ? "
                "WHERE UPPER(approval_id) = UPPER(?) AND status = 'running'",
                ("failed" if error else "done", json.dumps(mask(concerns or [])), error, utc_now(), approval_id),
            )
            if cur.rowcount != 1:
                raise ApprovalStateError(f"{approval_id} has no second opinion running")
        return self._require_opinion(approval_id)

    def second_opinion(self, approval_id: str) -> SecondOpinion | None:
        with connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM second_opinion WHERE UPPER(approval_id) = UPPER(?)", (approval_id.strip(),)
            ).fetchone()
        return _opinion(row) if row else None

    def _require_opinion(self, approval_id: str) -> SecondOpinion:
        opinion = self.second_opinion(approval_id)
        if opinion is None:
            raise ApprovalStateError(f"{approval_id} has no second opinion")
        return opinion

    def reopen(self, approval_id: str) -> None:
        """Undo a claim when the ERP refused to create the bill."""
        with connect(self.db_path) as conn:
            conn.execute(
                """
                UPDATE approval
                   SET status = 'pending', decided_at = NULL, decided_by = NULL, decided_role = NULL,
                       decision_note = NULL, override_reason = NULL
                 WHERE UPPER(approval_id) = UPPER(?) AND status = 'approved' AND bill_ref IS NULL
                """,
                (approval_id,),
            )
