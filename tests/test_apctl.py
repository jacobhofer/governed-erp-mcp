"""apctl end to end: seed, draft through the server tool, then decide from the CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from governed_erp_mcp.audit import AuditLog
from governed_erp_mcp.cli import run
from governed_erp_mcp.config import Settings
from governed_erp_mcp.documents import DocumentStore, document_id
from governed_erp_mcp.server import create_services
from tests.helpers import draft, make_invoice


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data = tmp_path / "data"
    monkeypatch.setenv("GEM_DATA_DIR", str(data))
    monkeypatch.setenv("GEM_TODAY", "2026-12-15")
    monkeypatch.setenv("GEM_ACTOR", "pat.clerk")
    assert run(["seed"]) == 0
    return data


@pytest.fixture
def svc(env: Path):
    return create_services(Settings.from_env(role="ap_agent", actor="mcp:ap_agent"))


def test_seed_twice_needs_force(env, capsys):
    assert run(["seed"]) == 1
    assert run(["seed", "--force"]) == 0
    assert "Archived the previous audit log" in capsys.readouterr().out


def test_list_show_approve(env, svc, capsys):
    approval_id = draft(svc, make_invoice(), summary="Clean 3-way match on PO000101")
    capsys.readouterr()

    assert run(["approvals", "list"]) == 0
    out = capsys.readouterr().out
    assert approval_id in out and "QOS-24117" in out and "2,871.00" in out

    assert run(["approvals", "show", approval_id]) == 0
    out = capsys.readouterr().out
    assert "Live re-check now" in out and "no extra flags needed" in out
    assert "Summary (untrusted, from mcp:ap_agent):" in out
    assert "Source   sha256:" in out and "Flags at draft time:\n  none" in out

    assert run(["approvals", "approve", approval_id]) == 0
    out = capsys.readouterr().out
    assert "Created ERP bill 000302" in out and "On Hold" in out

    assert run(["approvals", "list", "--status", "approved", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["approval_id"] == approval_id and rows[0]["bill_ref"] == "000302"


def test_documents_add_prints_the_id_an_agent_passes(env, tmp_path, capsys):
    text = "Invoice X-1\nTotal 10.00\n"
    invoice = tmp_path / "x-1.txt"
    invoice.write_text(text, encoding="utf-8")
    assert run(["documents", "add", str(invoice)]) == 0
    doc_id = capsys.readouterr().out.split()[0]
    assert doc_id == document_id(text)
    assert DocumentStore(env / "documents").get(doc_id) == text
    assert any(e["event"] == "document" and e["document_id"] == doc_id for e in AuditLog(env / "audit.jsonl").entries())
    assert run(["documents", "add", str(tmp_path / "missing.txt")]) == 2


def test_refusals_exit_1_and_are_audited(env, svc, capsys):
    approval_id = draft(svc, make_invoice(total=3000.00), recommendation="review")
    capsys.readouterr()
    assert run(["approvals", "approve", approval_id]) == 1
    assert "REFUSED" in capsys.readouterr().out
    assert run(["approvals", "approve", approval_id, "--override", "Freight added, confirmed with vendor rep"]) == 0
    capsys.readouterr()
    assert run(["audit", "tail", "-n", "50", "--json"]) == 0
    events = [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()]
    assert "refusal" in events and "approval" in events


def test_controller_flag(env, svc, capsys):
    inv = make_invoice(
        invoice_number="QOS-24190",
        po_number="PO000108",
        lines=[{"line_number": 1, "item_id": "CHAIR-ERG-MESH", "quantity": 24, "unit_price": 289.00}],
        total=6936.00,
    )
    approval_id = draft(svc, inv)
    assert run(["approvals", "approve", approval_id]) == 1
    assert run(["approvals", "approve", approval_id, "--role", "controller"]) == 0
    assert "as controller" in capsys.readouterr().out


def test_reject(env, svc, capsys):
    approval_id = draft(
        svc, make_invoice(vendor_id=None, vendor_name="Graywick Consulting Group"), recommendation="reject"
    )
    assert run(["approvals", "reject", approval_id, "--reason", "Vendor is not set up"]) == 0
    assert run(["approvals", "show", approval_id]) == 0
    out = capsys.readouterr().out
    assert "REJECTED" in out and "Vendor is not set up" in out


def test_audit_verify_names_the_first_bad_entry(env, svc, capsys):
    draft(svc, make_invoice())
    assert run(["audit", "verify"]) == 0
    assert "chain intact" in capsys.readouterr().out

    log = env / "audit.jsonl"
    lines = log.read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[1])
    entry["actor"] = "someone-else"
    lines[1] = json.dumps(entry)
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert run(["audit", "verify"]) == 1
    assert "FAILED at entry seq 2 (line 2)" in capsys.readouterr().out


def test_registry_show_reports_review_status(env, capsys, monkeypatch):
    assert run(["registry", "show"]) == 0
    out = capsys.readouterr().out
    assert "draft_bill" in out and "write" in out and "human" in out
    assert "ap_intake" in out and "[ok]" in out
    assert "ap_intake_workflow: role ap_agent, runs in code, budget $0.10 per invoice" in out
    assert "step extract: claude-haiku-5-5 (effort low, thinking off), prompt prompts/extract_invoice.md" in out
    assert "(missing)" not in out
    monkeypatch.setenv("GEM_TODAY", "2027-07-01")
    assert run(["registry", "show"]) == 0
    assert "PAST REVIEW DATE" in capsys.readouterr().out


def test_registry_show_json(env, capsys):
    assert run(["registry", "show", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["tools"]["draft_bill"]["approval"] == "human"
    assert data["workflows"]["ap_intake"]["past_review"] is False


def test_knowledge_check_against_a_folder(env, tmp_path, monkeypatch, capsys):
    docs = tmp_path / "kb"
    docs.mkdir()
    (docs / "a.md").write_text(
        "---\nid: K-1\ntitle: Thresholds\nowner: finance-policy\nreview_by: 2027-01-31\nsource: manual\n"
        "rules:\n  ap.controller_threshold_usd: 5000\n---\n## Limits\nOver 5000 needs a controller.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GEM_KNOWLEDGE_DIR", str(docs))
    assert run(["knowledge", "check"]) == 0
    (docs / "b.md").write_text(
        "---\nid: K-2\ntitle: Old matrix\nowner: finance-policy\nreview_by: 2025-01-31\nsource: binder\n"
        "rules:\n  ap.controller_threshold_usd: 10000\n---\n## Limits\nOver 10000.\n",
        encoding="utf-8",
    )
    assert run(["knowledge", "check"]) == 1
    out = capsys.readouterr().out
    assert "K-2" in out and "STALE" in out and "Conflict on ap.controller_threshold_usd" in out


def test_unknown_backend_is_a_usage_error(env, monkeypatch):
    monkeypatch.setenv("GEM_BACKEND", "sap")
    assert run(["approvals", "list"]) == 2


def test_show_and_approve_with_a_second_opinion(env, svc, capsys, monkeypatch):
    approval_id = draft(svc, make_invoice(), summary="Clean 3-way match on PO000101")
    svc.approvals.request_second_opinion(
        approval_id, model="claude-opus-5-5", reasons=["it needs a controller"], requested_by="workflow:test"
    )
    capsys.readouterr()
    assert run(["approvals", "show", approval_id]) == 0
    out = capsys.readouterr().out
    assert "Second opinion (claude-opus-5-5, asked because: it needs a controller):" in out
    assert "still running" in out and "To approve: the second opinion to finish" in out
    assert run(["approvals", "approve", approval_id]) == 1
    assert "REFUSED: The second opinion on" in capsys.readouterr().out

    svc.approvals.finish_second_opinion(approval_id, concerns=["Account 2209987731 is new for this vendor."])
    assert run(["approvals", "show", approval_id]) == 0
    out = capsys.readouterr().out
    assert "  - Account ****7731 is new for this vendor." in out and "--override with a reason" in out
    assert run(["approvals", "approve", approval_id]) == 1
    assert "1 concern from its second opinion" in capsys.readouterr().out
    assert run(["approvals", "approve", approval_id, "--override", "Called the vendor on file, it's fine"]) == 0
