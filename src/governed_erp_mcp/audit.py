"""Append-only, hash-chained JSONL audit log.

Each line is one JSON object. Its `hash` is the SHA-256 of the canonical JSON
of every other field, and its `prev_hash` is the previous line's `hash`, so
editing, deleting or reordering any line breaks the chain from that point on.
`verify()` walks the file and names the first entry that does not check out.

A hash chain on its own cannot tell that the last few lines were cut off, so a
small SQLite file next to the log keeps the head of the chain (seq and hash).
That same SQLite file is the cross-process lock: `BEGIN IMMEDIATE` serializes
writers on Windows, macOS and Linux without fcntl or msvcrt.

Bank numbers are masked before an entry is hashed or written.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from governed_erp_mcp.masking import mask

GENESIS_HASH = "0" * 64
RESERVED_KEYS = frozenset({"seq", "ts", "event", "actor", "prev_hash", "hash"})


class AuditError(RuntimeError):
    """The log cannot be written safely (for example, its last line is corrupt)."""


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def entry_hash(entry: dict[str, Any]) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    entries: int
    first_bad_seq: int | None = None
    first_bad_line: int | None = None
    reason: str | None = None

    def describe(self) -> str:
        if self.ok:
            return f"OK: {self.entries} entries, chain intact"
        where = f"entry seq {self.first_bad_seq}" if self.first_bad_seq is not None else "an entry"
        return f"FAILED at {where} (line {self.first_bad_line}): {self.reason}"


class _ChainLock:
    """Cross-process lock and chain-head anchor, both in one SQLite file."""

    def __init__(self, path: Path, timeout_s: float = 30.0) -> None:
        self.path = path
        self.timeout_s = timeout_s
        self.conn: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=self.timeout_s, isolation_level=None)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS head ("
                " id INTEGER PRIMARY KEY CHECK (id = 1), seq INTEGER NOT NULL, hash TEXT NOT NULL)"
            )
            conn.execute("BEGIN IMMEDIATE")
        except Exception:
            conn.close()
            raise
        self.conn = conn
        return conn

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        conn, self.conn = self.conn, None
        if conn is None:
            return
        try:
            conn.execute("COMMIT" if exc_type is None else "ROLLBACK")
        finally:
            conn.close()


def _read_anchor(lock_path: Path) -> tuple[int, str] | None:
    if not lock_path.exists():
        return None
    conn = sqlite3.connect(lock_path, timeout=30)
    try:
        row = conn.execute("SELECT seq, hash FROM head WHERE id = 1").fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    return (int(row[0]), str(row[1])) if row else None


def _last_line(path: Path) -> bytes | None:
    """Last non-empty line of the file, read from the end."""
    if not path.exists():
        return None
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        pos = handle.tell()
        buf = b""
        while pos > 0:
            step = min(8192, pos)
            pos -= step
            handle.seek(pos)
            buf = handle.read(step) + buf
            stripped = buf.rstrip(b"\r\n")
            if b"\n" in stripped:
                return stripped.rsplit(b"\n", 1)[1]
        stripped = buf.rstrip(b"\r\n")
        return stripped or None


class AuditLog:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    def append(self, event: str, *, actor: str, **fields: Any) -> dict[str, Any]:
        clash = RESERVED_KEYS & fields.keys()
        if clash:
            raise ValueError(f"audit fields cannot use reserved keys: {sorted(clash)}")
        payload = mask(fields)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _ChainLock(self.lock_path) as conn:
            last_raw = _last_line(self.path)
            if last_raw is None:
                seq, prev_hash = 1, GENESIS_HASH
            else:
                try:
                    last = json.loads(last_raw.decode("utf-8"))
                    seq, prev_hash = int(last["seq"]) + 1, str(last["hash"])
                except (ValueError, KeyError, TypeError) as exc:
                    raise AuditError(
                        f"The last line of {self.path} is not a valid audit entry. "
                        "Refusing to write; run `apctl audit verify`."
                    ) from exc
            entry: dict[str, Any] = {
                "seq": seq,
                "ts": utc_now(),
                "event": event,
                "actor": actor,
                **payload,
                "prev_hash": prev_hash,
            }
            entry["hash"] = entry_hash(entry)
            with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(canonical_json(entry) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            conn.execute(
                "INSERT INTO head (id, seq, hash) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET seq = excluded.seq, hash = excluded.hash",
                (seq, entry["hash"]),
            )
        return entry

    def entries(self) -> Iterator[dict[str, Any]]:
        if not self.path.exists():
            return
        with self.path.open("rb") as handle:
            for raw in handle:
                text = raw.decode("utf-8").rstrip("\r\n")
                if text.strip():
                    yield json.loads(text)

    def tail(self, n: int = 20) -> list[dict[str, Any]]:
        if n <= 0:
            return []
        items: list[dict[str, Any]] = []
        for entry in self.entries():
            items.append(entry)
            if len(items) > n:
                items.pop(0)
        return items

    def verify(self) -> VerifyResult:
        prev_hash = GENESIS_HASH
        expected_seq = 1
        count = 0
        last_seq: int | None = None
        if self.path.exists():
            with self.path.open("rb") as handle:
                for lineno, raw in enumerate(handle, start=1):
                    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not text.strip():
                        return VerifyResult(False, count, expected_seq, lineno, "blank line in the log")
                    try:
                        entry = json.loads(text)
                    except ValueError:
                        return VerifyResult(False, count, expected_seq, lineno, "line is not valid JSON")
                    if not isinstance(entry, dict):
                        return VerifyResult(False, count, expected_seq, lineno, "line is not a JSON object")
                    seq = entry.get("seq")
                    if entry.get("hash") != entry_hash(entry):
                        return VerifyResult(False, count, seq, lineno, "hash mismatch: the entry was modified")
                    if entry.get("prev_hash") != prev_hash:
                        return VerifyResult(
                            False, count, seq, lineno, "prev_hash does not match the entry before it"
                        )
                    if seq != expected_seq:
                        return VerifyResult(
                            False, count, seq, lineno, f"sequence gap: expected seq {expected_seq}, found {seq}"
                        )
                    prev_hash = entry["hash"]
                    last_seq = seq
                    expected_seq += 1
                    count += 1

        anchor = _read_anchor(self.lock_path)
        if anchor is not None:
            anchor_seq, anchor_hash = anchor
            if last_seq is None or last_seq < anchor_seq:
                return VerifyResult(
                    False,
                    count,
                    (last_seq or 0) + 1,
                    count + 1,
                    f"log is truncated: the chain head says seq {anchor_seq}, the file ends at {last_seq or 0}",
                )
            if last_seq == anchor_seq and prev_hash != anchor_hash:
                return VerifyResult(False, count, last_seq, count, "last entry does not match the chain head")
        return VerifyResult(True, count)

    def archive(self, archive_dir: Path | None = None) -> Path | None:
        """Move the log and its chain head aside so a fresh chain can start.

        Used by `apctl seed --force`. Nothing is deleted. A chain head whose log is
        gone is archived too, because it is the evidence that a log existed.
        Returns the archived log, or None if there was no log.
        """
        if not (self.path.exists() or self.lock_path.exists()):
            return None
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        target_dir = archive_dir or self.path.parent / "audit-archive"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{self.path.stem}-{stamp}{self.path.suffix}"
        archived = None
        if self.path.exists():
            shutil.move(str(self.path), target)
            archived = target
        if self.lock_path.exists():
            shutil.move(str(self.lock_path), target.with_name(target.name + ".lock"))
        return archived
