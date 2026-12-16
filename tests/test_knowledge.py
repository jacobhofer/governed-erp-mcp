from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from governed_erp_mcp.knowledge import KnowledgeBase, tokenize

TODAY = date(2026, 12, 15)


def write_doc(folder: Path, name: str, front: str, body: str) -> None:
    (folder / name).write_text(f"---\n{front.strip()}\n---\n{body}", encoding="utf-8")


@pytest.fixture
def docs(tmp_path: Path) -> Path:
    write_doc(
        tmp_path,
        "thresholds.md",
        """
id: POL-T-001
title: Approval thresholds
owner: finance-policy
review_by: 2027-06-30
source: Policy manual 3.1
rules:
  ap.controller_threshold_usd: 5000
""",
        "# Approval thresholds\n\n## Who approves\n\nBills over $5,000 need a controller. AP clerks approve the rest.\n\n"
        "## Exceptions\n\nNone.\n",
    )
    write_doc(
        tmp_path,
        "old-matrix.md",
        """
id: POL-T-002
title: Approval matrix (2024)
owner: finance-policy
review_by: 2025-01-31
source: 2024 binder
rules:
  ap.controller_threshold_usd: 10000
""",
        "## Matrix\n\nController approval is needed over $10,000.\n",
    )
    write_doc(
        tmp_path,
        "tolerance.md",
        """
id: POL-T-003
title: Price tolerance
owner: ap-operations
review_by: 2027-03-31
source: AP handbook
rules:
  ap.price_tolerance_pct: 2
""",
        "## Tolerance\n\nUnit prices may differ from the PO by up to 2 percent.\n",
    )
    return tmp_path


def test_tokenize_handles_thousands_and_plurals():
    assert tokenize("Bills over $5,000 need approvals") == ["bill", "over", "5000", "need", "approval"]


def test_search_returns_cited_chunks(docs):
    kb = KnowledgeBase(docs, today=TODAY)
    out = kb.search("who approves bills over 5000", top_k=2)
    top = out["results"][0]
    assert top["doc_id"] == "POL-T-001"
    assert top["citation"] == "POL-T-001 § Who approves"
    assert top["owner"] == "finance-policy" and top["review_by"] == "2027-06-30"
    assert top["source"] == "Policy manual 3.1"
    assert not top["stale"]


def test_stale_doc_warns(docs):
    kb = KnowledgeBase(docs, today=TODAY)
    out = kb.search("controller approval matrix 10000", top_k=3)
    assert any(r["doc_id"] == "POL-T-002" and r["stale"] for r in out["results"])
    assert any("past its review date 2025-01-31" in w for w in out["warnings"])


def test_conflicting_rules_warn_and_name_the_enforced_value(docs):
    kb = KnowledgeBase(docs, today=TODAY, enforced={"ap.controller_threshold_usd": 5000})
    out = kb.search("controller threshold", top_k=3)
    conflict = [w for w in out["warnings"] if w.startswith("Conflict")]
    assert conflict == [
        "Conflict on ap.controller_threshold_usd: POL-T-001 says 5000, POL-T-002 says 10000. The server enforces 5000."
    ]


def test_no_warning_when_unrelated(docs):
    kb = KnowledgeBase(docs, today=TODAY)
    out = kb.search("price tolerance percent", top_k=1)
    assert out["results"][0]["doc_id"] == "POL-T-003"
    assert out["warnings"] == []


def test_today_controls_staleness(docs):
    kb = KnowledgeBase(docs, today=date(2025, 1, 1))
    assert kb.stale_docs() == []


def test_check_reports_everything(docs):
    kb = KnowledgeBase(docs, today=TODAY, enforced={"ap.controller_threshold_usd": 5000, "ap.price_tolerance_pct": 2.5})
    report = kb.check()
    assert report["stale"] == ["POL-T-002"]
    assert len(report["conflicts"]) == 1
    assert report["drift"] == ["POL-T-003 sets ap.price_tolerance_pct = 2 but the server enforces 2.5"]
    assert not report["ok"]


def test_bad_frontmatter_is_reported_not_searched(docs):
    (docs / "broken.md").write_text("---\ntitle: No id\n---\nbody", encoding="utf-8")
    (docs / "plain.md").write_text("# Just markdown\n", encoding="utf-8")
    kb = KnowledgeBase(docs, today=TODAY)
    problems = " ".join(kb.problems)
    assert "broken.md: invalid frontmatter" in problems and "plain.md: no YAML frontmatter" in problems
    assert set(kb.docs) == {"POL-T-001", "POL-T-002", "POL-T-003"}


def test_no_match_warns(docs):
    out = KnowledgeBase(docs, today=TODAY).search("zebra migration")
    assert out["results"] == [] and out["warnings"]
