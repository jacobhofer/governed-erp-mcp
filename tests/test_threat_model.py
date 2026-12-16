"""docs/threat-model.md names the code and the tests behind each control. Keep those names true."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOC = (ROOT / "docs" / "threat-model.md").read_text(encoding="utf-8")
TESTS = sorted(set(re.findall(r"`(tests/test_\w+\.py)::(test_\w+)`", DOC)))
FILES = sorted(set(re.findall(r"`([\w/]+\.(?:py|yaml))`", DOC)))


def test_the_doc_names_its_tests_and_code():
    assert len(TESTS) >= 40 and len(FILES) >= 15


@pytest.mark.parametrize(("path", "name"), TESTS, ids=[f"{p}::{n}" for p, n in TESTS])
def test_every_named_test_exists(path, name):
    source = (ROOT / path).read_text(encoding="utf-8")
    assert re.search(rf"^(async )?def {name}\(", source, re.MULTILINE), f"{path}::{name} is gone"


@pytest.mark.parametrize("name", FILES)
def test_every_named_file_exists(name):
    assert (ROOT / name).exists() or (ROOT / "src" / "governed_erp_mcp" / name).exists(), name
