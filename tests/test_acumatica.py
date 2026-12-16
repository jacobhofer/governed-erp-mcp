"""The Acumatica adapter against a fake contract-based REST API (httpx.MockTransport)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator

import httpx
import pytest

from governed_erp_mcp.approvals import ApprovalStore
from governed_erp_mcp.config import AcumaticaSettings, ConfigError
from governed_erp_mcp.erp import ERPError
from governed_erp_mcp.erp.acumatica import PO_LINE_FIELDS, AcumaticaERP, odata_str, unwrap, wrap
from governed_erp_mcp.matching import MatchConfig, three_way_match
from governed_erp_mcp.models import BillLine, NewBill
from tests.helpers import make_invoice

PREFIX = "/entity/Default/24.200.001"


def w(value):
    return {"value": value}


VENDORS = [
    {
        "id": "b1",
        "VendorID": w("V1001"),
        "VendorName": w("Quillfeather Office Supply"),
        "Status": w("Active"),
        "Terms": w("NET30"),
        "CurrencyID": w("USD"),
        "MainContact": {"Phone1": w("555-0101")},
    },
    {
        "id": "b2",
        "VendorID": w("V1005"),
        "VendorName": w("Okenfold Fabrication Works"),
        "Status": w("On Hold"),
        "Terms": w("NET60"),
        "CurrencyID": w("USD"),
        "MainContact": {"Phone1": w("555-0105")},
    },
    {
        "id": "b3",
        "VendorID": w("V'2001"),
        "VendorName": w("O'Brien Fasteners"),
        "Status": w("Active"),
        "CurrencyID": w("USD"),
    },
]

PO = {
    "id": "p1",
    "OrderNbr": w("PO000101"),
    "Type": w("Normal"),
    "VendorID": w("V1001"),
    "Status": w("Open"),
    "Date": w("2026-10-05T00:00:00+00:00"),
    "CurrencyID": w("USD"),
    "Description": w("Office supplies Q4"),
    "Details": [
        {
            "LineNbr": w(2),
            "InventoryID": w("TONER-BK-85"),
            "Description": w("Black toner cartridge 85A"),
            "UOM": w("EA"),
            "OrderQty": w(12.0),
            "UnitCost": w(68.0),
            PO_LINE_FIELDS["received_qty"]: w(12.0),
            PO_LINE_FIELDS["billed_qty"]: w(0.0),
        },
        {
            "LineNbr": w(1),
            "InventoryID": w("PAPER-LTR-CS"),
            "Description": w("Copy paper, letter, 10-ream case"),
            "UOM": w("CS"),
            "OrderQty": w(40.0),
            "UnitCost": w(42.5),
            PO_LINE_FIELDS["received_qty"]: w(40.0),
            PO_LINE_FIELDS["billed_qty"]: w(0.0),
        },
        {
            "LineNbr": w(3),
            "InventoryID": w("PEN-GEL-BLK"),
            "Description": w("Gel pens, black, box of 12"),
            "UOM": w("BX"),
            "OrderQty": w(25.0),
            "UnitCost": w(14.2),
            PO_LINE_FIELDS["received_qty"]: w(25.0),
            PO_LINE_FIELDS["billed_qty"]: w(0.0),
        },
    ],
}

BILLS = [
    {
        "id": "x1",
        "Type": w("Bill"),
        "ReferenceNbr": w("000777"),
        "Vendor": w("V1001"),
        "VendorRef": w("QOS-11"),
        "Date": w("2026-09-01T00:00:00+00:00"),
        "Amount": w(10.0),
        "Status": w("Closed"),
        "Hold": w(False),
        "Details": [],
    },
]


class FakeAcumatica:
    """Just enough of the contract-based API: cookie session, OData $filter, PUT /Bill."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.logins = 0
        self.valid_session: str | None = None
        self.expire_once = False
        self.always_401 = False
        self.created: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/entity/auth/login":
            body = json.loads(request.content)
            if body.get("password") != "secret":
                return httpx.Response(401)
            self.logins += 1
            self.valid_session = f"s{self.logins}"
            return httpx.Response(204, headers={"set-cookie": f"ASP.NET_SessionId={self.valid_session}; path=/"})
        if path == "/entity/auth/logout":
            self.valid_session = None
            return httpx.Response(204)

        if self.always_401 or request.headers.get("cookie", "") != f"ASP.NET_SessionId={self.valid_session}":
            return httpx.Response(401)
        if self.expire_once:
            self.expire_once = False
            self.valid_session = None
            return httpx.Response(401)

        assert path.startswith(PREFIX), path
        entity = path[len(PREFIX) :]
        flt = request.url.params.get("$filter", "")
        if request.method == "GET" and entity == "/Vendor":
            return httpx.Response(200, json=[v for v in VENDORS if self._matches(v, flt)])
        if request.method == "GET" and entity == "/PurchaseOrder":
            return httpx.Response(200, json=[PO] if "'PO000101'" in flt else [])
        if request.method == "GET" and entity == "/Bill":
            return httpx.Response(200, json=[b for b in BILLS if self._matches(b, flt)])
        if request.method == "PUT" and entity == "/Bill":
            body = json.loads(request.content)
            self.created.append(body)
            amount = sum(d["Qty"]["value"] * d["UnitCost"]["value"] for d in body["Details"])
            return httpx.Response(
                200,
                json={
                    **body,
                    "id": "new",
                    "ReferenceNbr": w("000999"),
                    "Amount": w(amount),
                    "Status": w("On Hold" if body["Hold"]["value"] else "Balanced"),
                },
            )
        return httpx.Response(404)

    @staticmethod
    def _literal(text: str) -> str:
        return text.replace("''", "'")

    def _matches(self, record: dict, flt: str) -> bool:
        for field, literal in re.findall(r"(\w+) eq '((?:[^']|'')*)'", flt):
            if field == "Type":
                continue
            if unwrap(record, field) != self._literal(literal):
                return False
        for literal, field in re.findall(r"substringof\('((?:[^']|'')*)', (\w+)\)", flt):
            if self._literal(literal).lower() not in (unwrap(record, field) or "").lower():
                return False
        return True


@pytest.fixture
def fake() -> FakeAcumatica:
    return FakeAcumatica()


@pytest.fixture
def acu(fake) -> Iterator[AcumaticaERP]:
    settings = AcumaticaSettings(base_url="https://erp.example.test", username="api", password="secret", tenant="Demo")
    erp = AcumaticaERP(settings, transport=httpx.MockTransport(fake))
    yield erp
    erp.close()


def test_odata_quotes_are_escaped():
    assert odata_str("O'Brien") == "'O''Brien'"
    assert odata_str("a''b") == "'a''''b'"


def test_values_are_wrapped():
    assert wrap(5) == {"value": 5}
    assert unwrap({"X": {"value": 5}}, "X") == 5
    assert unwrap({"X": {}}, "X", "d") == "d"
    assert unwrap({}, "X", "d") == "d"


def test_logs_in_first_with_tenant(acu, fake):
    acu.get_vendor("V1001")
    login = fake.requests[0]
    assert login.url.path == "/entity/auth/login"
    assert json.loads(login.content) == {"name": "api", "password": "secret", "company": "Demo"}
    assert fake.requests[1].url.path == f"{PREFIX}/Vendor"


def test_get_vendor_maps_fields_and_hides_bank(acu):
    vendor = acu.get_vendor("V1001")
    assert vendor.name == "Quillfeather Office Supply" and vendor.phone == "555-0101"
    assert vendor.bank is None and vendor.bank_visible is False
    assert acu.get_vendor("V9999") is None


def test_filter_quotes_are_escaped_on_the_wire(acu, fake):
    vendor = acu.get_vendor("V'2001")
    assert vendor.name == "O'Brien Fasteners"
    sent = fake.requests[-1].url.params["$filter"]
    assert sent == "VendorID eq 'V''2001'"


def test_find_vendors_searches_by_word_and_ranks(acu, fake):
    ranked = acu.find_vendors("QUILLFEATHER OFFICE SUPPLY CO.")
    assert [v.vendor_id for _, v in ranked] == ["V1001"]
    filters = [r.url.params.get("$filter") for r in fake.requests if r.url.path.endswith("/Vendor")]
    assert "substringof('quillfeather', VendorName)" in filters


def test_relogin_once_on_401(acu, fake):
    acu.get_vendor("V1001")
    fake.expire_once = True
    assert acu.get_vendor("V1005").status == "On Hold"
    assert fake.logins == 2


def test_second_401_is_an_error(acu, fake):
    acu.get_vendor("V1001")
    fake.always_401 = True
    with pytest.raises(ERPError, match="401 after logging in again"):
        acu.get_vendor("V1001")
    assert fake.logins == 2  # exactly one retry


def test_bad_password(fake):
    settings = AcumaticaSettings(base_url="https://erp.example.test", username="api", password="wrong")
    erp = AcumaticaERP(settings, transport=httpx.MockTransport(fake))
    with pytest.raises(ERPError, match="login failed"):
        erp.get_vendor("V1001")


def test_purchase_order_expands_details(acu, fake):
    po = acu.get_purchase_order("PO000101")
    assert fake.requests[-1].url.params["$expand"] == "Details"
    assert [line.line_number for line in po.lines] == [1, 2, 3]
    assert po.lines[0].received_qty == 40 and po.lines[0].billed_qty == 0
    assert po.order_date == "2026-10-05"
    assert acu.get_purchase_order("PO404") is None


def test_find_bills_normalizes_vendor_ref(acu):
    assert [b.ref_nbr for b in acu.find_bills(vendor_id="V1001", vendor_ref="qos - 11")] == ["000777"]
    assert acu.find_bills(vendor_id="V1001", vendor_ref="QOS-12") == []


def test_create_bill_puts_a_held_bill_with_wrapped_values(acu, fake):
    bill = acu.create_bill(
        NewBill(
            vendor_id="V1001",
            vendor_ref="QOS-24117",
            date="2026-11-18",
            description="APR-00001",
            lines=[
                BillLine(
                    po_number="PO000101",
                    po_line=1,
                    item_id="PAPER-LTR-CS",
                    description="Copy paper",
                    quantity=40,
                    unit_cost=42.5,
                )
            ],
            approval_id="APR-00001",
        )
    )
    put = next(r for r in fake.requests if r.method == "PUT")
    assert put.url.path == f"{PREFIX}/Bill"
    body = fake.created[0]
    assert body["Hold"] == {"value": True}
    assert body["Vendor"] == {"value": "V1001"} and body["VendorRef"] == {"value": "QOS-24117"}
    detail = body["Details"][0]
    assert detail["POOrderNbr"] == {"value": "PO000101"} and detail["POLine"] == {"value": 1}
    assert "remit" not in json.dumps(body).lower() and "account" not in json.dumps(body).lower()
    assert bill.ref_nbr == "000999" and bill.status == "On Hold" and bill.hold
    assert bill.approval_id == "APR-00001"


def test_close_logs_out(fake):
    settings = AcumaticaSettings(base_url="https://erp.example.test", username="api", password="secret")
    erp = AcumaticaERP(settings, transport=httpx.MockTransport(fake))
    erp.get_vendor("V1001")
    erp.close()
    assert fake.requests[-1].url.path == "/entity/auth/logout"


def test_any_printed_bank_details_are_flagged(acu, tmp_path):
    """The Default Vendor entity has no bank details, so the match cannot verify printed ones."""
    queue = ApprovalStore(tmp_path / "approvals.db")
    clean = three_way_match(make_invoice(), acu, queue, MatchConfig())
    assert clean.flag_codes == []
    printed = make_invoice(remit_to={"routing_number": "961000017", "account_number": "4417820093"})
    result = three_way_match(printed, acu, queue, MatchConfig())
    assert result.flag_codes == ["BANK_DETAILS_CHANGED"]
    assert "cannot be verified" in result.flags[0].message
    assert "555-0101" in result.flags[0].message


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("GEM_ACUMATICA_URL", "https://erp.example.test/")
    monkeypatch.setenv("GEM_ACUMATICA_USERNAME", "api")
    monkeypatch.setenv("GEM_ACUMATICA_PASSWORD", "secret")
    settings = AcumaticaSettings.from_env()
    assert settings.base_url == "https://erp.example.test" and settings.version == "24.200.001"
    monkeypatch.setenv("GEM_ACUMATICA_VERSION", "25.100.001")
    assert AcumaticaSettings.from_env().version == "25.100.001"
    monkeypatch.delenv("GEM_ACUMATICA_PASSWORD")
    with pytest.raises(ConfigError, match="GEM_ACUMATICA_PASSWORD"):
        AcumaticaSettings.from_env()
