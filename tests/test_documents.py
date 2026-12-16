from __future__ import annotations

import pytest

from governed_erp_mcp.documents import DocumentStore, document_id

TEXT = "Invoice INV-1\nTotal due: 10.00\n"


@pytest.fixture
def store(tmp_path) -> DocumentStore:
    return DocumentStore(tmp_path / "documents")


def test_a_document_is_stored_under_its_hash(store):
    doc_id = store.add(TEXT)
    assert doc_id == document_id(TEXT) and doc_id.startswith("sha256:")
    assert store.get(doc_id) == TEXT
    assert store.add(TEXT) == doc_id  # the same text again changes nothing
    assert len(list(store.root.iterdir())) == 1


def test_text_is_kept_byte_for_byte(store):
    text = "Line one\r\nLine two\n  indented\n"
    assert store.get(store.add(text)) == text


def test_a_document_edited_after_storing_reads_as_missing(store):
    doc_id = store.add(TEXT)
    path = store.root / f"{doc_id.removeprefix('sha256:')}.txt"
    path.write_bytes(TEXT.replace("10.00", "1,000.00").encode("utf-8"))
    assert store.get(doc_id) is None
    text, problem = store.source_for(doc_id)
    assert text is None and problem is not None and "changed after it was stored" in problem


@pytest.mark.parametrize(
    "bad_id",
    ["", "../registry.yaml", "sha256:../../registry", "sha256:" + "A" * 64, "sha256:" + "0" * 63, "md5:" + "0" * 32],
)
def test_an_id_has_to_be_a_sha256_hash(store, bad_id):
    store.add(TEXT)
    assert store.get(bad_id) is None


def test_no_document_id_means_a_person_compares(store):
    text, problem = store.source_for(None)
    assert text is None and problem is not None and "No document_id" in problem
    assert store.source_for(store.add(TEXT)) == (TEXT, None)
