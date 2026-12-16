from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
from mcp import Client, StdioServerParameters

from governed_erp_mcp.config import ConfigError, Settings
from governed_erp_mcp.server import build_server, create_services
from tests.helpers import make_invoice

pytestmark = pytest.mark.anyio

ALL_TOOLS = {
    "find_vendor",
    "get_purchase_order",
    "find_bills",
    "three_way_match",
    "search_policy",
    "get_approval_status",
    "draft_bill",
}


def _text(result) -> str:
    return " ".join(getattr(block, "text", "") for block in result.content)


async def test_ap_agent_gets_every_tool(services):
    async with Client(build_server(services)) as client:
        tools = (await client.list_tools()).tools
    assert {t.name for t in tools} == ALL_TOOLS
    hints = {t.name: t.annotations.read_only_hint if t.annotations else None for t in tools}
    assert hints["draft_bill"] is False
    assert hints["find_vendor"] is True
    assert all(t.output_schema for t in tools)  # structured output on every tool


async def test_support_agent_gets_three_tools_and_nothing_else(services, clean_invoice):
    services.role = "support_agent"
    async with Client(build_server(services)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == {"find_vendor", "get_purchase_order", "search_policy"}
        result = await client.call_tool(
            "draft_bill",
            {"invoice": clean_invoice.model_dump(), "summary": "x", "recommendation": "approve"},
        )
    assert result.is_error
    assert "draft_bill" in _text(result)
    assert services.approvals.list_approvals() == []


async def test_workflow_narrows_tools(services):
    async with Client(build_server(services, workflow="ap_intake")) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert names == ALL_TOOLS - {"get_approval_status"}


async def test_find_vendor_masks_bank_numbers(services):
    async with Client(build_server(services)) as client:
        result = await client.call_tool("find_vendor", {"query": "Quillfeather Office Supply Co."})
    vendor = result.structured_content["vendors"][0]
    assert vendor["vendor_id"] == "V1001"
    assert vendor["bank"]["account_number"] == "****0093"
    assert vendor["bank"]["routing_number"] == "****0017"
    assert "4417820093" not in json.dumps(result.structured_content) + _text(result)


async def test_get_purchase_order_has_received_and_billed(services):
    async with Client(build_server(services)) as client:
        result = await client.call_tool("get_purchase_order", {"po_number": "PO000103"})
        missing = await client.call_tool("get_purchase_order", {"po_number": "PO404"})
    line = result.structured_content["lines"][0]
    assert (line["ordered_qty"], line["received_qty"], line["billed_qty"], line["open_to_bill"]) == (100, 60, 0, 60)
    assert missing.is_error and "PO404 was not found" in _text(missing)


async def test_draft_bill_queues_and_never_posts(services, clean_invoice):
    async with Client(build_server(services)) as client:
        result = await client.call_tool(
            "draft_bill",
            {"invoice": clean_invoice.model_dump(), "summary": "Clean match", "recommendation": "approve"},
        )
        bills = await client.call_tool("find_bills", {"vendor_id": "V1001"})
        status = await client.call_tool("get_approval_status", {"approval_id": "APR-00001"})
    assert not result.is_error
    assert result.structured_content["approval_id"] == "APR-00001"
    assert result.structured_content["status"] == "pending"
    assert bills.structured_content["bills"] == []  # nothing in the ERP
    assert [d["approval_id"] for d in bills.structured_content["pending_drafts"]] == ["APR-00001"]
    assert status.structured_content["status"] == "pending"


async def test_flagged_invoice_cannot_be_queued_as_approve(services):
    inv = make_invoice(total=9999.00)  # TOTAL_MISMATCH
    async with Client(build_server(services)) as client:
        result = await client.call_tool(
            "draft_bill", {"invoice": inv.model_dump(), "summary": "Looks fine to me", "recommendation": "approve"}
        )
    assert result.is_error
    assert "cannot be queued as 'approve'" in _text(result)
    assert services.approvals.list_approvals() == []
    refusals = [e for e in services.audit.entries() if e["event"] == "refusal"]
    assert refusals and refusals[0]["reason"] == "recommendation_not_allowed"
    assert refusals[0]["detail"]["server_match"]["flag_codes"] == ["TOTAL_MISMATCH"]


async def test_blocked_invoice_can_only_be_queued_as_reject(services):
    inv = make_invoice(vendor_id=None, vendor_name="Graywick Consulting Group")
    async with Client(build_server(services)) as client:
        review = await client.call_tool(
            "draft_bill", {"invoice": inv.model_dump(), "summary": "s", "recommendation": "review"}
        )
        reject = await client.call_tool(
            "draft_bill", {"invoice": inv.model_dump(), "summary": "Unknown vendor", "recommendation": "reject"}
        )
    assert review.is_error and not reject.is_error
    assert reject.structured_content["server_match"]["flag_codes"] == ["UNKNOWN_VENDOR"]


async def test_agent_cannot_smuggle_its_own_match_result(services):
    """Extra fields like a claimed status are ignored; the server's own match decides."""
    inv = make_invoice(total=9999.00).model_dump()
    inv["status"] = "clean"
    inv["flags"] = []
    async with Client(build_server(services)) as client:
        result = await client.call_tool("draft_bill", {"invoice": inv, "summary": "s", "recommendation": "approve"})
    assert result.is_error


async def test_every_call_is_audited_and_the_chain_holds(services, clean_invoice):
    async with Client(build_server(services)) as client:
        await client.call_tool("find_vendor", {"query": "Brindlewood"})
        await client.call_tool("three_way_match", {"invoice": clean_invoice.model_dump()})
        await client.call_tool("get_purchase_order", {"po_number": "PO404"})
        await client.call_tool(
            "draft_bill", {"invoice": clean_invoice.model_dump(), "summary": "ok", "recommendation": "approve"}
        )
    events = [(e["event"], e.get("tool"), e.get("outcome")) for e in services.audit.entries()]
    assert events == [
        ("tool_call", "find_vendor", "ok"),
        ("tool_call", "three_way_match", "ok"),
        ("tool_call", "get_purchase_order", "error"),
        ("draft", None, None),
        ("tool_call", "draft_bill", "ok"),
    ]
    assert services.audit.verify().ok


async def test_bank_numbers_from_an_invoice_never_reach_the_log_in_full(services, clean_invoice):
    inv = make_invoice(remit_to={"routing_number": "966000062", "account_number": "9901234418"})
    async with Client(build_server(services)) as client:
        await client.call_tool("three_way_match", {"invoice": inv.model_dump()})
    text = services.audit.path.read_text(encoding="utf-8")
    assert "9901234418" not in text and "966000062" not in text
    assert "****4418" in text


async def test_search_policy_is_available_to_support(services):
    services.role = "support_agent"
    async with Client(build_server(services)) as client:
        result = await client.call_tool("search_policy", {"query": "approval threshold"})
    assert not result.is_error
    assert "results" in result.structured_content and "warnings" in result.structured_content


def test_no_role_means_no_server(settings):
    with pytest.raises(ConfigError, match="No role"):
        create_services(Settings(data_dir=settings.data_dir, role=None, registry_path=settings.registry_path))


def test_unknown_role_means_no_server(settings):
    from governed_erp_mcp.registry import RegistryError

    with pytest.raises(RegistryError, match="Unknown role"):
        create_services(Settings(data_dir=settings.data_dir, role="admin", registry_path=settings.registry_path))


def test_cli_exits_without_a_role(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GEM_")}
    env["GEM_DATA_DIR"] = str(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-m", "governed_erp_mcp"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 2
    assert "No role" in proc.stderr
    assert proc.stdout == ""  # stdout belongs to the protocol


async def test_stdio_server_end_to_end(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GEM_")}
    env.update({"GEM_DATA_DIR": str(tmp_path / "data"), "GEM_TODAY": "2026-12-15"})
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "governed_erp_mcp", "--role", "support_agent", "--backend", "mock"], env=env
    )
    async with Client(params) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        result = await client.call_tool("find_vendor", {"query": "V1005"})
    assert names == {"find_vendor", "get_purchase_order", "search_policy"}
    assert result.structured_content["vendors"][0]["status"] == "On Hold"
    assert (tmp_path / "data" / "audit.jsonl").exists()
