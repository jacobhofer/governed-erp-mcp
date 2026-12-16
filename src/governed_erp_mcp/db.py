"""SQLite helpers.

Connections are opened per operation and always closed, which keeps tools safe
to run from worker threads and lets Windows delete the files in tests.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def connect(path: Path, *, write: bool = False, timeout_s: float = 30.0) -> Iterator[sqlite3.Connection]:
    """Open a connection. With write=True the body runs in one BEGIN IMMEDIATE transaction."""
    conn = sqlite3.connect(path, timeout=timeout_s, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        if write:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        else:
            yield conn
    finally:
        conn.close()
