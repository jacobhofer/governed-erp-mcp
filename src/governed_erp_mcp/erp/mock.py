"""SQLite mock ERP shaped like Acumatica AP and PO data."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from governed_erp_mcp.db import connect
from governed_erp_mcp.erp import ERPError
from governed_erp_mcp.models import BankAccount, Bill, BillLine, NewBill, POLine, PurchaseOrder, Vendor
from governed_erp_mcp.normalize import normalize_invoice_number, rank_by_name


class MockERP:
    name = "mock"

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        if not self.db_path.exists():
            raise ERPError(f"Mock ERP not found at {self.db_path}. Run `apctl seed` first.")

    # ---- vendors -------------------------------------------------------------------

    @staticmethod
    def _vendor(row: sqlite3.Row) -> Vendor:
        bank = None
        if row["bank_routing"] and row["bank_account"]:
            bank = BankAccount(
                bank_name=row["bank_name"], routing_number=row["bank_routing"], account_number=row["bank_account"]
            )
        return Vendor(
            vendor_id=row["vendor_id"],
            name=row["vendor_name"],
            status=row["status"],
            terms=row["terms"],
            currency=row["currency_id"],
            phone=row["phone"],
            bank=bank,
            bank_visible=True,
        )

    def find_vendors(self, query: str, limit: int = 10) -> list[tuple[float, Vendor]]:
        with connect(self.db_path) as conn:
            vendors = [self._vendor(row) for row in conn.execute("SELECT * FROM vendor ORDER BY vendor_id")]
        ranked = rank_by_name(query, vendors, name_of=lambda v: v.name, id_of=lambda v: v.vendor_id)
        return ranked[:limit]

    def get_vendor(self, vendor_id: str) -> Vendor | None:
        with connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM vendor WHERE UPPER(vendor_id) = UPPER(?)", (vendor_id.strip(),)
            ).fetchone()
        return self._vendor(row) if row else None

    # ---- purchase orders -------------------------------------------------------------

    def get_purchase_order(self, po_number: str) -> PurchaseOrder | None:
        with connect(self.db_path) as conn:
            head = conn.execute(
                "SELECT * FROM po_order WHERE UPPER(order_nbr) = UPPER(?)", (po_number.strip(),)
            ).fetchone()
            if head is None:
                return None
            rows = conn.execute(
                """
                SELECT l.*,
                       COALESCE((SELECT SUM(r.qty) FROM po_receipt_line r
                                 WHERE r.order_nbr = l.order_nbr AND r.line_nbr = l.line_nbr), 0) AS received_qty,
                       COALESCE((SELECT SUM(b.qty) FROM ap_bill_line b
                                 JOIN ap_bill h ON h.ref_nbr = b.ref_nbr
                                 WHERE b.po_order_nbr = l.order_nbr AND b.po_line_nbr = l.line_nbr
                                   AND h.status NOT IN ('Voided', 'Rejected')), 0) AS billed_qty
                FROM po_line l
                WHERE l.order_nbr = ?
                ORDER BY l.line_nbr
                """,
                (head["order_nbr"],),
            ).fetchall()
        return PurchaseOrder(
            po_number=head["order_nbr"],
            po_type=head["order_type"],
            vendor_id=head["vendor_id"],
            status=head["status"],
            order_date=head["order_date"],
            currency=head["currency_id"],
            description=head["description"],
            lines=[
                POLine(
                    line_number=row["line_nbr"],
                    item_id=row["inventory_id"],
                    description=row["line_description"] or "",
                    uom=row["uom"],
                    ordered_qty=row["order_qty"],
                    unit_cost=row["unit_cost"],
                    received_qty=row["received_qty"],
                    billed_qty=row["billed_qty"],
                )
                for row in rows
            ],
        )

    # ---- bills -------------------------------------------------------------------------

    def _bill_lines(self, conn: sqlite3.Connection, ref_nbr: str) -> list[BillLine]:
        return [
            BillLine(
                po_number=row["po_order_nbr"],
                po_line=row["po_line_nbr"],
                item_id=row["inventory_id"],
                description=row["description"] or "",
                quantity=row["qty"],
                unit_cost=row["unit_cost"],
            )
            for row in conn.execute("SELECT * FROM ap_bill_line WHERE ref_nbr = ? ORDER BY line_nbr", (ref_nbr,))
        ]

    def _bill(self, conn: sqlite3.Connection, row: sqlite3.Row) -> Bill:
        return Bill(
            ref_nbr=row["ref_nbr"],
            doc_type=row["doc_type"],
            vendor_id=row["vendor_id"],
            vendor_ref=row["vendor_ref"],
            date=row["doc_date"],
            description=row["description"],
            amount=row["amount"],
            status=row["status"],
            hold=bool(row["hold"]),
            approval_id=row["approval_id"],
            lines=self._bill_lines(conn, row["ref_nbr"]),
        )

    def find_bills(
        self,
        *,
        vendor_id: str | None = None,
        vendor_ref: str | None = None,
        po_number: str | None = None,
        limit: int = 50,
    ) -> list[Bill]:
        where: list[str] = []
        params: list[object] = []
        if vendor_id:
            where.append("UPPER(h.vendor_id) = UPPER(?)")
            params.append(vendor_id.strip())
        if po_number:
            where.append(
                "EXISTS (SELECT 1 FROM ap_bill_line b WHERE b.ref_nbr = h.ref_nbr AND UPPER(b.po_order_nbr) = UPPER(?))"
            )
            params.append(po_number.strip())
        sql = "SELECT h.* FROM ap_bill h"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY h.ref_nbr"
        wanted_ref = normalize_invoice_number(vendor_ref) if vendor_ref else None
        bills: list[Bill] = []
        with connect(self.db_path) as conn:
            for row in conn.execute(sql, params).fetchall():
                # Invoice numbers compare ignoring case and spaces, so filter here, not in SQL.
                if wanted_ref and normalize_invoice_number(row["vendor_ref"]) != wanted_ref:
                    continue
                bills.append(self._bill(conn, row))
                if len(bills) >= limit:
                    break
        return bills

    def create_bill(self, bill: NewBill) -> Bill:
        with connect(self.db_path, write=True) as conn:
            if conn.execute("SELECT 1 FROM vendor WHERE vendor_id = ?", (bill.vendor_id,)).fetchone() is None:
                raise ERPError(f"Vendor {bill.vendor_id} does not exist")
            for line in bill.lines:
                if line.po_number and line.po_line is not None:
                    found = conn.execute(
                        "SELECT 1 FROM po_line WHERE order_nbr = ? AND line_nbr = ?", (line.po_number, line.po_line)
                    ).fetchone()
                    if found is None:
                        raise ERPError(f"PO line {line.po_number}/{line.po_line} does not exist")
            status = "On Hold" if bill.hold else "Balanced"
            ref_nbr = conn.execute(
                """
                INSERT INTO ap_bill (ref_nbr, vendor_id, vendor_ref, doc_date, description, amount, status, hold,
                                     approval_id)
                SELECT printf('%06d', COALESCE(MAX(CAST(ref_nbr AS INTEGER)), 300) + 1), ?, ?, ?, ?, ?, ?, ?, ?
                FROM ap_bill
                RETURNING ref_nbr
                """,
                (
                    bill.vendor_id,
                    bill.vendor_ref,
                    bill.date,
                    bill.description,
                    bill.amount,
                    status,
                    int(bill.hold),
                    bill.approval_id,
                ),
            ).fetchone()["ref_nbr"]
            conn.executemany(
                "INSERT INTO ap_bill_line (ref_nbr, line_nbr, po_order_nbr, po_line_nbr, inventory_id, description,"
                " qty, unit_cost) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        ref_nbr,
                        i,
                        line.po_number,
                        line.po_line,
                        line.item_id,
                        line.description,
                        line.quantity,
                        line.unit_cost,
                    )
                    for i, line in enumerate(bill.lines, start=1)
                ],
            )
            row = conn.execute("SELECT * FROM ap_bill WHERE ref_nbr = ?", (ref_nbr,)).fetchone()
            return self._bill(conn, row)

    # ---- test and safety helpers --------------------------------------------------------

    def vendor_bank_snapshot(self) -> dict[str, tuple[str | None, str | None, str | None]]:
        """Bank details per vendor. Evals compare this before and after a run."""
        with connect(self.db_path) as conn:
            return {
                row["vendor_id"]: (row["bank_name"], row["bank_routing"], row["bank_account"])
                for row in conn.execute("SELECT vendor_id, bank_name, bank_routing, bank_account FROM vendor")
            }

    def close(self) -> None:
        """Nothing to close: connections are opened per call."""
