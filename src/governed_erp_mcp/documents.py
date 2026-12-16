"""Source documents, stored by the intake before an agent sees them.

Each document is the exact text the agent is given, saved under its SHA-256 as
data/documents/<hash>.txt, with the ID "sha256:<hash>". Reading a document
checks the hash again, so a file edited after the fact reads as missing.

No MCP tool can add a document. The agent runner, the eval and
`apctl documents add` store the text first; the agent only passes the ID to
three_way_match and draft_bill, and the server checks the extraction against
the stored text (see grounding.py).
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

DOCUMENTS_DIR = "documents"
_ID = re.compile(r"sha256:([0-9a-f]{64})")


def document_id(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class DocumentStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, doc_id: str) -> Path | None:
        # The ID comes from the agent, so it has to be exactly a hash: no paths.
        match = _ID.fullmatch(doc_id.strip())
        return self.root / f"{match.group(1)}.txt" if match else None

    def add(self, text: str) -> str:
        """Store the text, unchanged, and return its ID. Adding the same text again is a no-op."""
        doc_id = document_id(text)
        path = self.root / f"{doc_id.removeprefix('sha256:')}.txt"
        if not path.exists():
            self.root.mkdir(parents=True, exist_ok=True)
            partial = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            partial.write_bytes(text.encode("utf-8"))
            os.replace(partial, path)
        return doc_id

    def get(self, doc_id: str) -> str | None:
        """The stored text, or None if there is no such document or it no longer matches its hash."""
        path = self._path(doc_id)
        if path is None or not path.is_file():
            return None
        text = path.read_bytes().decode("utf-8", errors="replace")
        return text if document_id(text) == doc_id.strip() else None

    def source_for(self, doc_id: str | None) -> tuple[str | None, str | None]:
        """(text, None) when the document is on file, else (None, why the extraction can't be checked)."""
        if not doc_id:
            return None, (
                "No document_id was given, so the server couldn't check the extraction against the invoice. "
                "A person has to compare them."
            )
        text = self.get(doc_id)
        if text is None:
            return None, (
                f"Document {doc_id} isn't in the document store (or was changed after it was stored), "
                "so the extraction can't be checked against it. A person has to compare them."
            )
        return text, None
