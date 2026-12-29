"""SQLite storage for message templates. Call from a blocking worker."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, TypedDict

from core.cache import cache
from core.database import DATA_DIR, database, parse_record_reference

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path


class TemplateRecord(TypedDict):
    id: int
    name: str
    content: str
    embed: dict[str, Any] | None
    buttons: list[dict[str, str]]
    created_at: int
    updated_at: int


def _decode_template(row: sqlite3.Row) -> TemplateRecord:
    return {
        "id": row["id"],
        "name": row["name"],
        "content": row["content"] or "",
        "embed": json.loads(row["embed_json"]) if row["embed_json"] else None,
        "buttons": json.loads(row["buttons_json"] or "[]"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class TemplateStore:
    def __init__(self, path: Path = DATA_DIR / "templates.db") -> None:
        self.path = path

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with database(self.path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS templates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    embed_json TEXT,
                    buttons_json TEXT NOT NULL DEFAULT '[]',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(user_id, name)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS templates_user_name ON templates(user_id, name COLLATE NOCASE)")

    def _names_key(self, user_id: int) -> str:
        return f"templates:names:{self.path}:{user_id}"

    def names(self, user_id: int) -> tuple[tuple[int, str], ...]:
        def load() -> tuple[tuple[int, str], ...]:
            with database(self.path) as conn:
                rows = conn.execute(
                    "SELECT id, name FROM templates WHERE user_id = ? ORDER BY name COLLATE NOCASE, id",
                    (user_id,),
                )
                return tuple((row["id"], row["name"]) for row in rows)

        return cache.get_or_set(self._names_key(user_id), load, ttl=60)

    def previews(self, user_id: int, limit: int) -> tuple[list[TemplateRecord], int]:
        """Read just the visible page and its total from the same database snapshot."""
        with database(self.path) as conn:
            rows = conn.execute(
                """
                SELECT id, name, content, embed_json, buttons_json, created_at, updated_at,
                       (SELECT COUNT(*) FROM templates WHERE user_id = ?) AS total
                FROM templates WHERE user_id = ? ORDER BY name COLLATE NOCASE, id LIMIT ?
                """,
                (user_id, user_id, limit),
            ).fetchall()
        return [_decode_template(row) for row in rows], rows[0]["total"] if rows else 0

    def find(self, user_id: int, name: str) -> TemplateRecord | None:
        reference = parse_record_reference(name.strip())
        if reference is None:
            return None
        with database(self.path) as conn:
            if isinstance(reference, int):
                query = "SELECT * FROM templates WHERE user_id = ? AND id = ?"
            else:
                query = "SELECT * FROM templates WHERE user_id = ? AND name = ?"
            row = conn.execute(query, (user_id, reference)).fetchone()
        return _decode_template(row) if row else None

    def exists(self, user_id: int, name: str) -> bool:
        with database(self.path) as conn:
            row = conn.execute(
                "SELECT 1 FROM templates WHERE user_id = ? AND name = ? LIMIT 1",
                (user_id, name),
            ).fetchone()
        return row is not None

    def delete_by_reference(self, user_id: int, name: str) -> str | None:
        reference = parse_record_reference(name.strip())
        if reference is None:
            return None
        with database(self.path) as conn:
            if isinstance(reference, int):
                query = "DELETE FROM templates WHERE user_id = ? AND id = ? RETURNING name"
            else:
                query = "DELETE FROM templates WHERE user_id = ? AND name = ? RETURNING name"
            row = conn.execute(query, (user_id, reference)).fetchone()
        if row is None:
            return None
        cache.delete(self._names_key(user_id))
        return row["name"]

    def save(self, user_id: int, name: str, data: dict[str, Any]) -> None:
        now = int(time.time())
        embed_json = json.dumps(data["embed"], separators=(",", ":")) if data.get("embed") else None
        buttons_json = json.dumps(data.get("buttons") or [], separators=(",", ":"))
        with database(self.path) as conn:
            conn.execute(
                """
                INSERT INTO templates (user_id, name, content, embed_json, buttons_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, name) DO UPDATE SET
                    content = excluded.content,
                    embed_json = excluded.embed_json,
                    buttons_json = excluded.buttons_json,
                    updated_at = excluded.updated_at
                """,
                (user_id, name, data.get("content") or "", embed_json, buttons_json, now, now),
            )
        cache.delete(self._names_key(user_id))

    def delete(self, user_id: int, template_id: int) -> int:
        with database(self.path) as conn:
            cursor = conn.execute("DELETE FROM templates WHERE user_id = ? AND id = ?", (user_id, template_id))
        cache.delete(self._names_key(user_id))
        return cursor.rowcount

    def delete_all(self, user_id: int) -> int:
        with database(self.path) as conn:
            cursor = conn.execute("DELETE FROM templates WHERE user_id = ?", (user_id,))
        cache.delete(self._names_key(user_id))
        return cursor.rowcount
