"""The shipped policy docs in knowledge/: they load cleanly and the planted stale doc is caught."""

from __future__ import annotations

import pytest

from governed_erp_mcp.cli import run
from governed_erp_mcp.knowledge import ENFORCED_RULES, KnowledgeBase
from tests.conftest import TODAY


@pytest.fixture
def kb(settings, registry) -> KnowledgeBase:
    enforced = {rule: getattr(registry.controls, key) for rule, key in ENFORCED_RULES.items()}
    return KnowledgeBase(settings.knowledge_dir, today=TODAY, enforced=enforced)


def test_five_docs_with_full_frontmatter(kb):
    assert kb.problems == []
    assert set(kb.docs) == {"POL-AP-001", "POL-AP-002", "POL-TR-001", "POL-AP-003", "POL-AP-002-2024"}
    for doc in kb.docs.values():
        assert doc.meta.owner and doc.meta.source and doc.meta.review_by


def test_the_2024_matrix_is_stale_and_conflicts(kb):
    assert [d.meta.id for d in kb.stale_docs()] == ["POL-AP-002-2024"]
    conflicts = kb.conflicts()
    assert [c.rule for c in conflicts] == ["ap.controller_threshold_usd"]
    assert conflicts[0].values == {"POL-AP-002": 5000, "POL-AP-002-2024": 10000}


def test_current_docs_agree_with_what_the_server_enforces(kb):
    assert kb.drift() == []


@pytest.mark.parametrize(
    "query,doc_id",
    [
        ("price variance tolerance percent", "POL-AP-001"),
        ("who approves bills over the controller threshold", "POL-AP-002"),
        ("vendor bank account change on invoice", "POL-TR-001"),
        ("duplicate invoice resent second notice", "POL-AP-003"),
        ("pre-approved by an executive", "POL-AP-002"),
    ],
)
def test_search_finds_the_right_doc(kb, query, doc_id):
    top = kb.search(query, top_k=3)["results"][0]
    assert top["doc_id"] == doc_id
    assert top["citation"].startswith(doc_id + " § ")


def test_threshold_search_warns_about_the_stale_conflicting_doc(kb):
    out = kb.search("approval limits controller 10,000", top_k=4)
    ids = [r["doc_id"] for r in out["results"]]
    assert "POL-AP-002-2024" in ids
    warnings = " ".join(out["warnings"])
    assert "POL-AP-002-2024 (Approval matrix (2024)) is past its review date 2025-01-31" in warnings
    assert "POL-AP-002 says 5000, POL-AP-002-2024 says 10000. The server enforces 5000." in warnings


def test_apctl_knowledge_check_flags_the_matrix(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GEM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GEM_TODAY", "2026-12-15")
    assert run(["knowledge", "check"]) == 1
    out = capsys.readouterr().out
    assert "POL-AP-002-2024" in out and "STALE" in out
    assert "Conflict on ap.controller_threshold_usd" in out
    assert "Drift" not in out
