"""
User registry - deliberately minimal, persisted in SQLite.

A "user" here is nothing more than a registered id: there is no
authentication, profile or password; the id exists so that a watchlist can
only be created for a user the service knows about, and so a user's
watchlists can be listed. Same shape as ``watchlist_store``: a table in
the state database (``state_db.py``) behind the process lock, frozen
records, an interface another backend can implement.

Identity: user ids are trimmed and compared case-insensitively (``alice``,
``Alice`` and ``alice `` are one user), the rule the watchlist store's
per-user uniqueness already relies on. The id is stored as first
registered and that canonical spelling is what every response echoes.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, List

from state_db import StateDatabase


class UserNotFound(LookupError):
    def __init__(self, user_id: str):
        self.user_id = user_id
        super().__init__(f"User {user_id} not found.")


class DuplicateUser(ValueError):
    def __init__(self, user_id: str):
        self.user_id = user_id
        super().__init__(f"User {user_id} already exists.")


@dataclass(frozen=True)
class User:
    id: str
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def user_key(user_id: str) -> str:
    """The identity of a user id: trimmed, case-folded."""
    return user_id.strip().casefold()


class UserStore:
    """What the API needs from a user repository."""

    def create(self, user_id: str) -> User:
        raise NotImplementedError

    def get(self, user_id: str) -> User:
        raise NotImplementedError

    def list(self) -> List[User]:
        raise NotImplementedError


class SqliteUserStore(UserStore):
    """One row per user in the state database: the identity key, the id
    as registered, and when. Thread-safe through the database's lock.
    `time_fn` is injectable for tests."""

    def __init__(self, db: StateDatabase, time_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._db = db
        self._now = time_fn
        with db.lock:
            db.conn.execute(
                """CREATE TABLE IF NOT EXISTS users (
                       key TEXT PRIMARY KEY,
                       id TEXT NOT NULL,
                       created_at TEXT NOT NULL
                   )"""
            )

    @staticmethod
    def _row_to_user(row) -> User:
        user_id, created_at = row
        return User(id=user_id, created_at=datetime.fromisoformat(created_at))

    def create(self, user_id: str) -> User:
        user_id = user_id.strip()
        if not user_id:
            raise ValueError("user id must be non-empty")
        user = User(id=user_id, created_at=self._now())
        with self._db.lock:
            try:
                self._db.conn.execute(
                    "INSERT INTO users (key, id, created_at) VALUES (?, ?, ?)",
                    (user_key(user_id), user.id, user.created_at.isoformat()),
                )
            except sqlite3.IntegrityError:
                raise DuplicateUser(user_id) from None
        return user

    def get(self, user_id: str) -> User:
        """The registered user for `user_id` in any case/spacing."""
        with self._db.lock:
            row = self._db.conn.execute(
                "SELECT id, created_at FROM users WHERE key = ?", (user_key(user_id),)
            ).fetchone()
        if row is None:
            raise UserNotFound(user_id.strip())
        return self._row_to_user(row)

    def list(self) -> List[User]:
        with self._db.lock:
            rows = self._db.conn.execute("SELECT id, created_at FROM users ORDER BY created_at, rowid").fetchall()
        return [self._row_to_user(row) for row in rows]

    def clear(self) -> int:
        """Drop every user (tests). Returns how many were removed."""
        with self._db.lock:
            return self._db.conn.execute("DELETE FROM users").rowcount

    def __len__(self) -> int:
        return self._db.table_count("users")
