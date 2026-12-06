"""
The SQLite database that holds the service's stored state - registered
users,  watchlists and portfolios - so that it survives restarts.

This is deliberately NOT the L2 cache file (`cache.py`), although both
live under the same directory by default: cache entries expire, get
evicted and can be wiped with `DELETE /cache`; stored state must do none
of those things. The two files can be deleted independently.

`StateDatabase` owns one connection (WAL, autocommit) and one lock; each
store creates its own table on it and serialises its operations with the
lock (FastAPI runs sync endpoints in a thread pool). `":memory:"` gives a
private, empty database - what the tests use.

If the file cannot be opened the constructor raises: a service that
silently ran without persistence would lose every write, so failing to
start is the honest outcome. `PRAGMA user_version` guards the schema: a
file from a different version is refused rather than misread.
"""

from __future__ import annotations

import os
import sqlite3
import threading

SCHEMA_VERSION = 1


class StateDatabase:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        try:
            if path != ":memory:":
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
        except (OSError, sqlite3.Error) as exc:
            raise RuntimeError(
                f"cannot open the state database at {path!r} (set MWL_STATE_DB to a writable path): {exc}"
            ) from exc
        (version,) = self.conn.execute("PRAGMA user_version").fetchone()
        if version not in (0, SCHEMA_VERSION):
            raise RuntimeError(
                f"state database {path!r} has schema version {version}, this build expects {SCHEMA_VERSION}"
            )
        self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def table_count(self, table: str) -> int:
        with self.lock:
            (count,) = self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return count

    def stats(self) -> dict:
        return {"backend": "sqlite", "path": self.path, "schema_version": SCHEMA_VERSION}

    def close(self) -> None:
        with self.lock:
            self.conn.close()
