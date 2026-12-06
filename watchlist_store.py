"""
Persistence for watchlists: a table in the SQLite state database
(``state_db.py``), so watchlists survive restarts.

* one connection and one lock (shared with the user store) serialise
  every operation - FastAPI runs sync endpoints in a thread pool; with
  several worker processes each opens the same file (WAL), and the
  database's constraints remain the final guard;
* the store hands out frozen records, so callers can't mutate stored
  state by accident, and every write goes through a method that
  validates the invariants in one place;
* ``WatchlistStore`` is the interface the API depends on, so another
  backend can replace ``SqliteWatchlistStore`` without touching the
  router.

Invariants enforced here (the router validates request *shape*; the store
validates *state*):

* a watchlist belongs to one user and has a non-empty name;
* a user cannot have two watchlists with the same name. Both the user id
  and the name are compared case-insensitively (``u1`` / ``U1``, ``Tech``
  / ``tech``), and the rule is a ``UNIQUE (user_key, name_key)``
  constraint in the table, not a scan a new code path could forget;
* symbols are stored in order (a JSON list) and are unique within a
  watchlist.

Ids are short random strings (``ID_LENGTH`` alphanumerics, e.g.
``k3Zp9QaB``) rather than UUIDs: 62**8 ~ 2e14 values is plenty, collisions
are checked under the lock anyway (and the primary key is the final
guard), and they are far easier to read, type and paste into a URL.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import string
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, List, Optional, Sequence, Tuple

from state_db import StateDatabase

ID_LENGTH = 8
_ID_ALPHABET = string.ascii_letters + string.digits


def new_short_id(length: int = ID_LENGTH) -> str:
    """A random, URL-safe, case-sensitive alphanumeric id."""
    return "".join(secrets.choice(_ID_ALPHABET) for _ in range(length))


class WatchlistNotFound(LookupError):
    """No watchlist with the given id."""

    def __init__(self, watchlist_id: str):
        self.watchlist_id = watchlist_id
        super().__init__(f"Watchlist {watchlist_id} not found.")


class DuplicateWatchlistName(ValueError):
    """The user already has a watchlist with this name."""

    def __init__(self, user_id: str, name: str):
        self.user_id = user_id
        self.name = name
        super().__init__(f"User {user_id} already has a watchlist named '{name}'.")


@dataclass(frozen=True)
class Watchlist:
    """One stored watchlist. `symbols` is ordered: position 1 is
    `symbols[0]`. Frozen so a record handed out can't be edited in place;
    writes go through the store."""

    id: str
    user_id: str
    name: str
    symbols: tuple = field(default_factory=tuple)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class WatchlistStore:
    """What the API needs from a watchlist repository."""

    def create(self, user_id: str, name: str, symbols: Sequence[str]) -> Watchlist:
        raise NotImplementedError

    def get(self, watchlist_id: str) -> Watchlist:
        raise NotImplementedError

    def update(
        self, watchlist_id: str, name: Optional[str] = None, symbols: Optional[Sequence[str]] = None
    ) -> Watchlist:
        """Replace the name and/or the whole ordered symbol list; None keeps
        the current value."""
        raise NotImplementedError

    def delete(self, watchlist_id: str) -> Watchlist:
        raise NotImplementedError

    def list_for_user(self, user_id: str) -> List[Watchlist]:
        raise NotImplementedError


class SqliteWatchlistStore(WatchlistStore):
    """Table-backed store. Thread-safe through the database's lock.
    `id_fn` and `time_fn` are injectable for tests."""

    _COLUMNS = "id, user_id, name, symbols, created_at, updated_at"

    def __init__(
        self,
        db: StateDatabase,
        id_fn: Callable[[], str] = new_short_id,
        time_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._db = db
        self._new_id = id_fn
        self._now = time_fn
        with db.lock:
            db.conn.execute(
                """CREATE TABLE IF NOT EXISTS watchlists (
                       id TEXT PRIMARY KEY,
                       user_key TEXT NOT NULL,
                       user_id TEXT NOT NULL,
                       name_key TEXT NOT NULL,
                       name TEXT NOT NULL,
                       symbols TEXT NOT NULL,
                       created_at TEXT NOT NULL,
                       updated_at TEXT NOT NULL,
                       UNIQUE (user_key, name_key)
                   )"""
            )
            db.conn.execute("CREATE INDEX IF NOT EXISTS idx_watchlists_user ON watchlists(user_key, created_at)")

    # -- helpers (call with the lock held) ---------------------------------
    @staticmethod
    def _user_key(user_id: str) -> str:
        return user_id.strip().casefold()

    @classmethod
    def _name_key(cls, user_id: str, name: str) -> Tuple[str, str]:
        return cls._user_key(user_id), name.casefold()

    @staticmethod
    def _row_to_item(row) -> Watchlist:
        item_id, user_id, name, symbols, created_at, updated_at = row
        return Watchlist(
            id=item_id,
            user_id=user_id,
            name=name,
            symbols=tuple(json.loads(symbols)),
            created_at=datetime.fromisoformat(created_at),
            updated_at=datetime.fromisoformat(updated_at),
        )

    def _require(self, watchlist_id: str) -> Watchlist:
        row = self._db.conn.execute(
            f"SELECT {self._COLUMNS} FROM watchlists WHERE id = ?", (watchlist_id,)
        ).fetchone()
        if row is None:
            raise WatchlistNotFound(watchlist_id)
        return self._row_to_item(row)

    def _check_name_free(self, user_id: str, name: str, except_id: Optional[str] = None) -> None:
        user_key, name_key = self._name_key(user_id, name)
        row = self._db.conn.execute(
            "SELECT id FROM watchlists WHERE user_key = ? AND name_key = ?", (user_key, name_key)
        ).fetchone()
        if row is not None and row[0] != except_id:
            raise DuplicateWatchlistName(user_id, name)

    def _unused_id(self) -> str:
        for _ in range(100):
            candidate = self._new_id()
            if self._db.conn.execute("SELECT 1 FROM watchlists WHERE id = ?", (candidate,)).fetchone() is None:
                return candidate
        raise RuntimeError("could not allocate a unique watchlist id")  # pragma: no cover

    @staticmethod
    def _clean_symbols(symbols: Sequence[str]) -> tuple:
        cleaned = tuple(symbols)
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("symbols must be unique within a watchlist")
        if any(not s for s in cleaned):
            raise ValueError("symbols must be non-empty")
        return cleaned

    @staticmethod
    def _clean_name(name: str) -> str:
        name = name.strip()
        if not name:
            raise ValueError("watchlist name must be non-empty")
        return name

    # -- WatchlistStore -----------------------------------------------------
    def create(self, user_id: str, name: str, symbols: Sequence[str] = ()) -> Watchlist:
        if not user_id:
            raise ValueError("user id must be non-empty")
        name = self._clean_name(name)
        symbols = self._clean_symbols(symbols)
        user_key, name_key = self._name_key(user_id, name)
        with self._db.lock:
            self._check_name_free(user_id, name)
            now = self._now()
            item = Watchlist(
                id=self._unused_id(), user_id=user_id, name=name, symbols=symbols, created_at=now, updated_at=now
            )
            try:
                self._db.conn.execute(
                    "INSERT INTO watchlists (id, user_key, user_id, name_key, name, symbols, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (item.id, user_key, user_id, name_key, name, json.dumps(list(symbols)),
                     now.isoformat(), now.isoformat()),
                )
            except sqlite3.IntegrityError:  # another process got there first
                raise DuplicateWatchlistName(user_id, name) from None
            return item

    def get(self, watchlist_id: str) -> Watchlist:
        with self._db.lock:
            return self._require(watchlist_id)

    def update(
        self, watchlist_id: str, name: Optional[str] = None, symbols: Optional[Sequence[str]] = None
    ) -> Watchlist:
        """Replace the name and/or the whole ordered symbol list. A None
        argument keeps the current value, so a rename doesn't have to
        resend the symbols and a re-order doesn't have to resend the name."""
        if name is not None:
            name = self._clean_name(name)
        if symbols is not None:
            symbols = self._clean_symbols(symbols)
        with self._db.lock:
            current = self._require(watchlist_id)
            if name is None:
                name = current.name
            if symbols is None:
                symbols = current.symbols
            self._check_name_free(current.user_id, name, except_id=watchlist_id)
            now = self._now()
            _, name_key = self._name_key(current.user_id, name)
            try:
                self._db.conn.execute(
                    "UPDATE watchlists SET name_key = ?, name = ?, symbols = ?, updated_at = ? WHERE id = ?",
                    (name_key, name, json.dumps(list(symbols)), now.isoformat(), watchlist_id),
                )
            except sqlite3.IntegrityError:
                raise DuplicateWatchlistName(current.user_id, name) from None
            return self._require(watchlist_id)

    def delete(self, watchlist_id: str) -> Watchlist:
        with self._db.lock:
            item = self._require(watchlist_id)
            self._db.conn.execute("DELETE FROM watchlists WHERE id = ?", (watchlist_id,))
            return item

    def list_for_user(self, user_id: str) -> List[Watchlist]:
        with self._db.lock:
            rows = self._db.conn.execute(
                f"SELECT {self._COLUMNS} FROM watchlists WHERE user_key = ? ORDER BY created_at, rowid",
                (self._user_key(user_id),),
            ).fetchall()
        return [self._row_to_item(row) for row in rows]

    # -- maintenance ----------------------------------------------------------
    def clear(self) -> int:
        """Drop everything (tests). Returns how many watchlists were removed."""
        with self._db.lock:
            return self._db.conn.execute("DELETE FROM watchlists").rowcount

    def __len__(self) -> int:
        return self._db.table_count("watchlists")
