"""Short-lived SQLite transactions for the bot's blocking workers."""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
MAX_SQLITE_INT = (1 << 63) - 1


@contextmanager
def database(path: Path | str, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """Commit or roll back, then close. Use immediate for read-modify-write operations."""
    with closing(sqlite3.connect(path, timeout=10)) as conn, conn:
        conn.row_factory = sqlite3.Row
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn


def parse_record_reference(name: str) -> str | int | None:
    """Return a literal name, a row ID, or None for an invalid reserved id: reference."""
    if not name.startswith("id:"):
        return name
    raw = name[3:].strip()
    if not raw.isascii() or not raw.isdigit():
        return None
    raw = raw.lstrip("0")
    if not raw or len(raw) > 19:
        return None
    value = int(raw)
    return value if value <= MAX_SQLITE_INT else None


def parse_record_id(name: str) -> int | None:
    """Accept only the numeric form used by autocomplete."""
    reference = parse_record_reference(name)
    return reference if isinstance(reference, int) else None
