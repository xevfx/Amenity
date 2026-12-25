"""Buffer command usage on the gateway and persist batches from worker threads."""

from __future__ import annotations

import time
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING

from core.database import DATA_DIR, database

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterator

    import discord

DB_PATH = DATA_DIR / "installed_users.db"


@dataclass(frozen=True, slots=True)
class InstalledUser:
    user_id: int
    username: str | None
    display_name: str | None
    first_seen: int
    last_seen: int
    command_count: int

    def merged_with(self, newer: InstalledUser) -> InstalledUser:
        return InstalledUser(
            self.user_id,
            newer.username or self.username,
            newer.display_name or self.display_name,
            min(self.first_seen, newer.first_seen),
            max(self.last_seen, newer.last_seen),
            self.command_count + newer.command_count,
        )


_pending_users: dict[int, InstalledUser] = {}
_pending_users_lock = Lock()
# Only workers take this lock. A list must never see the gap between draining
# the in-memory buffer and committing it to SQLite.
_database_lock = Lock()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS installed_users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            display_name TEXT,
            first_seen INTEGER NOT NULL,
            last_seen INTEGER NOT NULL,
            command_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_installed_users_last_seen ON installed_users(last_seen)")


@contextmanager
def _user_database() -> Iterator[sqlite3.Connection]:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with database(DB_PATH) as conn:
        _ensure_schema(conn)
        yield conn


def init_installed_users_db() -> None:
    with _user_database():
        pass


def track_installed_user(user: discord.abc.User) -> None:
    seen_at = int(time.time())
    user_id = int(user.id)
    username = getattr(user, "name", None)
    display_name = getattr(user, "display_name", None) or getattr(user, "global_name", None)
    with _pending_users_lock:
        previous = _pending_users.get(user_id)
        _pending_users[user_id] = InstalledUser(
            user_id,
            username,
            display_name,
            previous.first_seen if previous else seen_at,
            seen_at,
            previous.command_count + 1 if previous else 1,
        )


def _write_batch(batch: dict[int, InstalledUser]) -> None:
    with _user_database() as conn:
        conn.executemany(
            """
            INSERT INTO installed_users (user_id, username, display_name, first_seen, last_seen, command_count)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = COALESCE(excluded.username, installed_users.username),
                display_name = COALESCE(excluded.display_name, installed_users.display_name),
                first_seen = MIN(installed_users.first_seen, excluded.first_seen),
                last_seen = MAX(installed_users.last_seen, excluded.last_seen),
                command_count = installed_users.command_count + excluded.command_count
            """,
            (
                (user.user_id, user.username, user.display_name, user.first_seen, user.last_seen, user.command_count)
                for user in batch.values()
            ),
        )


def flush_installed_users() -> int:
    global _pending_users
    with _database_lock:
        with _pending_users_lock:
            if not _pending_users:
                return 0
            batch, _pending_users = _pending_users, {}
        try:
            _write_batch(batch)
        except Exception:
            # Keep counts and any newer names received during the failed write.
            with _pending_users_lock:
                for user_id, user in batch.items():
                    newer = _pending_users.get(user_id)
                    _pending_users[user_id] = user.merged_with(newer) if newer else user
            raise
        return len(batch)


def list_installed_users(*, include_pending: bool = True) -> list[InstalledUser]:
    with _database_lock, _user_database() as conn:
        rows = conn.execute(
            "SELECT user_id, username, display_name, first_seen, last_seen, command_count FROM installed_users"
        )
        users = {row["user_id"]: InstalledUser(*row) for row in rows}
        with _pending_users_lock:
            pending = _pending_users.copy() if include_pending else {}

    for user_id, user in pending.items():
        stored = users.get(user_id)
        users[user_id] = stored.merged_with(user) if stored else user
    return sorted(users.values(), key=lambda user: (-user.last_seen, user.user_id))
