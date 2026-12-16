"""Acumatica backend on the contract-based REST API (Default endpoint).

  * Logs in at /entity/auth/login and keeps the session cookies; logs out on close().
  * Field values travel wrapped as {"value": ...} in both directions.
  * OData string literals escape single quotes by doubling them.
  * A 401 triggers one re-login and one retry; a second 401 is an error.
  * Reads Vendor, PurchaseOrder ($expand=Details) and Bill; creates bills on hold with PUT /Bill.

Vendor bank details are not on the Default Vendor entity, so this backend
reports them as not visible and the match flags any bank details printed on an
invoice for a person to verify.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from governed_erp_mcp.config import AcumaticaSettings
from governed_erp_mcp.erp import ERPError
from governed_erp_mcp.models import Bill, BillLine, NewBill, POLine, PurchaseOrder, Vendor
from governed_erp_mcp.normalize import name_tokens, normalize_invoice_number, rank_by_name

log = logging.getLogger(__name__)

# PurchaseOrderDetail field names. received_qty and billed_qty are the two to
# check against your instance: open the Default endpoint in Web Service
# Endpoints (SM207060) or GET /entity/Default/<version>/PurchaseOrder/$adHocSchema.
# If your endpoint does not expose one of them, extend the endpoint to map the
# POLine field and put the new name here.
PO_LINE_FIELDS: dict[str, str] = {
    "line_number": "LineNbr",
    "item_id": "InventoryID",
    "description": "Description",
    "uom": "UOM",
    "ordered_qty": "OrderQty",
    "unit_cost": "UnitCost",
    "received_qty": "QtyOnReceipts",
    "billed_qty": "BilledQty",
}

# BillDetail fields used to link a bill line to a PO line.
BILL_LINE_FIELDS: dict[str, str] = {
    "po_type": "POOrderType",
    "po_number": "POOrderNbr",
    "po_line": "POLine",
    "item_id": "InventoryID",
    "description": "TransactionDescription",
    "quantity": "Qty",
    "unit_cost": "UnitCost",
}


def odata_str(value: str) -> str:
    """Quote a value as an OData string literal: O'Brien -> 'O''Brien'."""
    return "'" + str(value).replace("'", "''") + "'"


def wrap(value: Any) -> dict[str, Any]:
    return {"value": value}


def unwrap(record: dict[str, Any] | None, field: str, default: Any = None) -> Any:
    if not record:
        return default
    value = record.get(field)
    if isinstance(value, dict):
        return value.get("value", default)
    return default if value is None else value


def _date(value: Any) -> str | None:
    return str(value)[:10] if value else None


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


class AcumaticaERP:
    name = "acumatica"

    def __init__(self, settings: AcumaticaSettings, *, transport: httpx.BaseTransport | None = None) -> None:
        self.settings = settings
        self._client = httpx.Client(
            base_url=settings.base_url,
            transport=transport,
            timeout=settings.timeout_s,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )
        self._prefix = f"/entity/{settings.endpoint}/{settings.version}"
        self._logged_in = False

    # ---- session ---------------------------------------------------------------------------

    def login(self) -> None:
        body = {"name": self.settings.username, "password": self.settings.password}
        if self.settings.tenant:
            body["company"] = self.settings.tenant
        if self.settings.branch:
            body["branch"] = self.settings.branch
        try:
            response = self._client.post("/entity/auth/login", json=body)
        except httpx.HTTPError as exc:
            raise ERPError(f"Acumatica login failed: {exc}") from exc
        if response.status_code not in (200, 204):
            raise ERPError(f"Acumatica login failed with HTTP {response.status_code}")
        self._logged_in = True

    def close(self) -> None:
        if self._logged_in:
            try:
                self._client.post("/entity/auth/logout")
            except httpx.HTTPError:
                log.warning("Acumatica logout failed", exc_info=True)
            self._logged_in = False
        self._client.close()

    def __enter__(self) -> AcumaticaERP:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None, json: Any = None) -> Any:
        if not self._logged_in:
            self.login()
        url = self._prefix + path
        try:
            response = self._client.request(method, url, params=params, json=json)
            if response.status_code == 401:
                log.info("Acumatica session expired; logging in again")
                self._logged_in = False
                self.login()
                response = self._client.request(method, url, params=params, json=json)
        except httpx.HTTPError as exc:
            raise ERPError(f"Acumatica {method} {path} failed: {exc}") from exc
        if response.status_code == 401:
            raise ERPError(f"Acumatica {method} {path} returned 401 after logging in again")
        if response.status_code >= 400:
            raise ERPError(f"Acumatica {method} {path} returned HTTP {response.status_code}: {response.text[:300]}")
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    def _list(self, entity: str, *, where: str | None = None, expand: str | None = None, top: int = 50) -> list[dict]:
        params: dict[str, Any] = {"$top": top}
        if where:
            params["$filter"] = where
        if expand:
            params["$expand"] = expand
        data = self._request("GET", f"/{entity}", params=params)
        return data if isinstance(data, list) else []

    # ---- vendors ---------------------------------------------------------------------------------

    @staticmethod
    def _vendor(record: dict[str, Any]) -> Vendor:
        contact = record.get("MainContact") if isinstance(record.get("MainContact"), dict) else None
        return Vendor(
            vendor_id=unwrap(record, "VendorID", ""),
            name=unwrap(record, "VendorName", ""),
            status=unwrap(record, "Status", "Active"),
            terms=unwrap(record, "Terms"),
            currency=unwrap(record, "CurrencyID", "USD") or "USD",
            phone=unwrap(contact, "Phone1"),
            bank=None,
            bank_visible=False,  # not on the Default Vendor entity
        )

    def find_vendors(self, query: str, limit: int = 10) -> list[tuple[float, Vendor]]:
        query = (query or "").strip()
        if not query:
            return []
        found: dict[str, Vendor] = {}
        if " " not in query:
            for record in self._list("Vendor", where=f"VendorID eq {odata_str(query)}", expand="MainContact", top=1):
                vendor = self._vendor(record)
                found[vendor.vendor_id] = vendor
        tokens = sorted(name_tokens(query), key=len, reverse=True)
        if tokens:
            # OData only offers substring search, so fetch on the most distinctive word and rank here.
            needle = odata_str(tokens[0])
            for record in self._list(
                "Vendor", where=f"substringof({needle}, VendorName)", expand="MainContact", top=25
            ):
                vendor = self._vendor(record)
                found.setdefault(vendor.vendor_id, vendor)
        ranked = rank_by_name(query, found.values(), name_of=lambda v: v.name, id_of=lambda v: v.vendor_id)
        return ranked[:limit]

    def get_vendor(self, vendor_id: str) -> Vendor | None:
        records = self._list("Vendor", where=f"VendorID eq {odata_str(vendor_id.strip())}", expand="MainContact", top=1)
        return self._vendor(records[0]) if records else None

    # ---- purchase orders ---------------------------------------------------------------------------

    @staticmethod
    def _po_line(record: dict[str, Any]) -> POLine:
        f = PO_LINE_FIELDS
        return POLine(
            line_number=int(unwrap(record, f["line_number"], 0) or 0),
            item_id=(unwrap(record, f["item_id"]) or None),
            description=unwrap(record, f["description"], "") or "",
            uom=unwrap(record, f["uom"]),
            ordered_qty=_float(unwrap(record, f["ordered_qty"])),
            unit_cost=_float(unwrap(record, f["unit_cost"])),
            received_qty=_float(unwrap(record, f["received_qty"])),
            billed_qty=_float(unwrap(record, f["billed_qty"])),
        )

    def get_purchase_order(self, po_number: str) -> PurchaseOrder | None:
        records = self._list(
            "PurchaseOrder", where=f"OrderNbr eq {odata_str(po_number.strip())}", expand="Details", top=5
        )
        if not records:
            return None
        records.sort(key=lambda r: unwrap(r, "Type") != "Normal")
        record = records[0]
        return PurchaseOrder(
            po_number=unwrap(record, "OrderNbr", po_number),
            po_type=unwrap(record, "Type", "Normal"),
            vendor_id=unwrap(record, "VendorID", ""),
            status=unwrap(record, "Status", ""),
            order_date=_date(unwrap(record, "Date")),
            currency=unwrap(record, "CurrencyID", "USD") or "USD",
            description=unwrap(record, "Description"),
            lines=sorted((self._po_line(d) for d in record.get("Details") or []), key=lambda line: line.line_number),
        )

    # ---- bills -------------------------------------------------------------------------------------

    @staticmethod
    def _bill(record: dict[str, Any]) -> Bill:
        f = BILL_LINE_FIELDS
        lines = [
            BillLine(
                po_number=unwrap(d, f["po_number"]),
                po_line=unwrap(d, f["po_line"]),
                item_id=unwrap(d, f["item_id"]),
                description=unwrap(d, f["description"], "") or "",
                quantity=_float(unwrap(d, f["quantity"])),
                unit_cost=_float(unwrap(d, f["unit_cost"])),
            )
            for d in record.get("Details") or []
        ]
        return Bill(
            ref_nbr=unwrap(record, "ReferenceNbr", ""),
            doc_type=unwrap(record, "Type", "Bill"),
            vendor_id=unwrap(record, "Vendor", ""),
            vendor_ref=unwrap(record, "VendorRef", "") or "",
            date=_date(unwrap(record, "Date")),
            description=unwrap(record, "Description"),
            amount=_float(unwrap(record, "Amount")),
            status=unwrap(record, "Status", ""),
            hold=bool(unwrap(record, "Hold", False)),
            lines=lines,
        )

    def find_bills(
        self,
        *,
        vendor_id: str | None = None,
        vendor_ref: str | None = None,
        po_number: str | None = None,
        limit: int = 50,
    ) -> list[Bill]:
        if po_number and not vendor_id:
            po = self.get_purchase_order(po_number)
            if po is None:
                return []
            vendor_id = po.vendor_id
        clauses = ["Type eq 'Bill'"]
        if vendor_id:
            clauses.append(f"Vendor eq {odata_str(vendor_id.strip())}")
        elif vendor_ref:
            # Without a vendor we can only ask for the exact text; the normalized check runs below.
            clauses.append(f"VendorRef eq {odata_str(vendor_ref.strip())}")
        records = self._list("Bill", where=" and ".join(clauses), expand="Details" if po_number else None, top=500)
        wanted = normalize_invoice_number(vendor_ref) if vendor_ref else None
        bills = []
        for record in records:
            bill = self._bill(record)
            if wanted and normalize_invoice_number(bill.vendor_ref) != wanted:
                continue
            if po_number and not any(
                (line.po_number or "").upper() == po_number.strip().upper() for line in bill.lines
            ):
                continue
            bills.append(bill)
        return bills[:limit]

    def create_bill(self, bill: NewBill) -> Bill:
        f = BILL_LINE_FIELDS
        details = []
        for line in bill.lines:
            detail: dict[str, Any] = {
                f["description"]: wrap(line.description),
                f["quantity"]: wrap(line.quantity),
                f["unit_cost"]: wrap(line.unit_cost),
            }
            if line.item_id:
                detail[f["item_id"]] = wrap(line.item_id)
            if line.po_number and line.po_line is not None:
                detail[f["po_type"]] = wrap("Normal")
                detail[f["po_number"]] = wrap(line.po_number)
                detail[f["po_line"]] = wrap(line.po_line)
            details.append(detail)
        body: dict[str, Any] = {
            "Type": wrap("Bill"),
            "Vendor": wrap(bill.vendor_id),
            "VendorRef": wrap(bill.vendor_ref),
            "Description": wrap(bill.description),
            "Hold": wrap(bill.hold),
            "Details": details,
        }
        if bill.date:
            body["Date"] = wrap(bill.date)
        created = self._request("PUT", "/Bill", params={"$expand": "Details"}, json=body)
        if not isinstance(created, dict):
            raise ERPError("Acumatica did not return the created bill")
        result = self._bill(created)
        result.approval_id = bill.approval_id
        return result
