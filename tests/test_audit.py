from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from governed_erp_mcp.audit import GENESIS_HASH, AuditError, AuditLog


def _lines(log: AuditLog) -> list[str]:
    return log.path.read_text(encoding="utf-8").splitlines()


def _write_lines(log: AuditLog, lines: list[str]) -> None:
    log.path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def test_append_builds_a_chain(audit):
    first = audit.append("tool_call", actor="mcp:ap_agent", tool="find_vendor", args={"query": "x"})
    second = audit.append("draft", actor="mcp:ap_agent", approval_id="APR-00001")
    assert first["seq"] == 1 and first["prev_hash"] == GENESIS_HASH
    assert second["seq"] == 2 and second["prev_hash"] == first["hash"]
    result = audit.verify()
    assert result.ok and result.entries == 2
    assert "chain intact" in result.describe()


def test_empty_log_verifies(audit):
    assert audit.verify().ok


def test_bank_numbers_are_masked_before_writing(audit):
    audit.append(
        "tool_call",
        actor="mcp:ap_agent",
        args={"remit_to": {"routing_number": "965000055", "account_number": "2209987731"}},
        note="Please wire to account 2209987731 today",
    )
    text = audit.path.read_text(encoding="utf-8")
    assert "2209987731" not in text and "965000055" not in text
    assert "****7731" in text and "****0055" in text
    assert audit.verify().ok


def test_document_ids_survive_masking(audit):
    """A SHA-256 in hex often has 8 digits in a row; the ID must still come through whole."""
    doc_id = "sha256:172db6c22b61c224dada28d012f8c542aac15bf0014aa17c58021660fc22f8ce"
    entry = audit.append("document", actor="intake", document_id=doc_id, note=f"stored {doc_id}; acct 2209987731")
    assert entry["document_id"] == doc_id
    assert entry["note"] == f"stored {doc_id}; acct ****7731"


def test_modified_entry_is_named(audit):
    for i in range(5):
        audit.append("tool_call", actor="a", n=i)
    lines = _lines(audit)
    entry = json.loads(lines[2])
    entry["n"] = 99
    lines[2] = json.dumps(entry)
    _write_lines(audit, lines)
    result = audit.verify()
    assert not result.ok
    assert result.first_bad_seq == 3 and result.first_bad_line == 3
    assert "modified" in result.reason


def test_deleted_entry_is_named(audit):
    for i in range(5):
        audit.append("tool_call", actor="a", n=i)
    lines = _lines(audit)
    del lines[1]
    _write_lines(audit, lines)
    result = audit.verify()
    assert not result.ok
    assert result.first_bad_seq == 3  # the entry after the gap no longer links
    assert "prev_hash" in result.reason


def test_rehashed_forgery_still_breaks_the_link(audit):
    """Recomputing an edited entry's own hash does not help: the next entry still points at the old one."""
    from governed_erp_mcp.audit import entry_hash

    for i in range(3):
        audit.append("tool_call", actor="a", n=i)
    lines = _lines(audit)
    entry = json.loads(lines[0])
    entry["n"] = 42
    entry["hash"] = entry_hash(entry)
    lines[0] = json.dumps(entry)
    _write_lines(audit, lines)
    result = audit.verify()
    assert not result.ok and result.first_bad_seq == 2


def test_truncated_tail_is_detected(audit):
    for i in range(4):
        audit.append("tool_call", actor="a", n=i)
    _write_lines(audit, _lines(audit)[:2])
    result = audit.verify()
    assert not result.ok
    assert "truncated" in result.reason
    assert result.first_bad_seq == 3


def test_reserved_keys_are_rejected(audit):
    with pytest.raises(ValueError, match="reserved"):
        audit.append("tool_call", actor="a", hash="nope")


def test_corrupt_tail_refuses_to_write(audit):
    audit.append("tool_call", actor="a")
    with audit.path.open("a", encoding="utf-8") as handle:
        handle.write('{"seq": 2, "trunc')
    with pytest.raises(AuditError, match="Refusing to write"):
        audit.append("tool_call", actor="a")


def test_tail(audit):
    for i in range(10):
        audit.append("tool_call", actor="a", n=i)
    assert [e["n"] for e in audit.tail(3)] == [7, 8, 9]


def test_archive_moves_the_log_aside(audit):
    audit.append("tool_call", actor="a")
    target = audit.archive()
    assert target is not None and target.exists()
    assert not audit.path.exists()
    fresh = audit.append("seed", actor="a")
    assert fresh["seq"] == 1 and audit.verify().ok


def test_archive_keeps_a_chain_head_whose_log_is_gone(audit):
    audit.append("tool_call", actor="a")
    audit.path.unlink()
    assert "truncated" in (audit.verify().reason or "")  # the chain head is the evidence
    assert audit.archive() is None
    assert not audit.lock_path.exists()
    [kept] = audit.lock_path.parent.joinpath("audit-archive").glob("*.lock")
    assert kept.stat().st_size > 0


WRITER = """
import sys
from governed_erp_mcp.audit import AuditLog
log = AuditLog(sys.argv[1])
for i in range(int(sys.argv[3])):
    log.append("tool_call", actor="writer-" + sys.argv[2], n=i)
"""


def test_parallel_processes_keep_the_chain_intact(tmp_path: Path):
    path = tmp_path / "audit.jsonl"
    procs = [subprocess.Popen([sys.executable, "-c", WRITER, str(path), str(w), "15"]) for w in range(4)]
    for proc in procs:
        assert proc.wait(timeout=120) == 0
    log = AuditLog(path)
    result = log.verify()
    assert result.ok, result.describe()
    assert result.entries == 60
