"""
Two-tier TTL cache for upstream (yfinance / Yahoo Finance) results.

    lookup ──► L1 memory ──miss──► L2 disk (SQLite) ──miss──► (caller fetches live)
                  ▲                    │
                  └──── promotion ─────┘        writes go to both (write-through)

Used by `stock_router` in front of its two upstream choke points (the
`.info` snapshot and the chart window fetch). It provides exactly what a
cache in front of a rate-limited upstream needs and nothing else:

* **TTL per entry** - the caller decides how long a value stays fresh
  (a closed price window can live a day, a live price minutes). An
  entry's clock (`stored_at` / `expires_at`) is identical in both tiers:
  promotion from disk never extends a value's life, and wall-clock time
  (`time.time`) is used so persisted expiries survive restarts.
* **Stale retention** - an expired entry is kept for `stale_max_age`
  more seconds so the caller can serve it when the upstream cannot be
  reached (budget exhausted, Yahoo down) instead of failing; `lookup`
  returns the entry with its state, the caller decides.
* **Two bounded tiers** - L1 is in-process memory, LRU-bounded by entry
  count. L2 is a SQLite file, LRU-bounded by stored bytes (values are
  pickled; they include pandas DataFrames, whose `attrs` survive); its
  only purpose is to survive restarts, which empty L1. An entry that
  had expired before a restart comes back *stale* (usable for
  stale-if-error only), never fresh.
* **Single-flight** - `single_flight(key)` is a per-key lock so that
  concurrent misses on one key result in one upstream call; waiters
  re-check the cache once the first fetch has stored its result.
* **Counters** - hits / misses / stale serves and L2→L1 promotions, for
  `/status` (`l1` / `l2` structural details come from the tiers).
* **Read-only listing** - `peek_prefix(prefix)` returns every entry whose
  key starts with `prefix` and which tier(s) hold it, for inspection
  (`/status/{symbol}`). Unlike `lookup` it changes nothing: no LRU
  recency, no promotion, no counters, no deletion.
* **L2 can never fail a request.** The disk tier is an optimisation: if
  the file cannot be opened the cache runs L1-only; if an operation
  fails (locked database, disk full, a corrupt row) the request proceeds
  as if it were an L2 miss, the error is logged and counted, and after
  `DISK_ERROR_LIMIT` consecutive failures L2 is switched off for the
  rest of the process. A file written by an earlier schema is detected
  (`PRAGMA user_version`) and rebuilt rather than tripped over.

Time is read through an injectable `time_fn` shared by both tiers
(patch `TieredCache._now`) so tests can drive expiry with a fake clock.
Thread-safe. The cache is per process: multiple workers each keep their
own (as the rate limiter does); a shared backend such as Redis is the
answer for both if that is ever needed.
"""

from __future__ import annotations

import logging
import os
import pickle
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_MAX_ENTRIES = 1024
DEFAULT_DISK_MAX_MB = 256
DEFAULT_STALE_MAX_AGE_SECONDS = 3600.0
# Consecutive L2 failures after which the disk tier is switched off.
DISK_ERROR_LIMIT = 3
# Bumped whenever the `cache` table changes shape. A file carrying another
# version (including 0: the pre-reset cache, which had no `stored_at`) is
# rebuilt on open - its entries are from another design anyway.
SCHEMA_VERSION = 2


def env_seconds(name: str, default: float) -> float:
    """A non-negative number from the environment, or `default` when the
    variable is unset, blank, negative or not a number."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return float(default)
    try:
        value = float(raw)
    except ValueError:
        return float(default)
    return value if value >= 0 else float(default)


@dataclass(frozen=True)
class Entry:
    """A cached value and its clock: fresh until `expires_at`, then stale."""

    value: Any
    stored_at: float
    expires_at: float

    def is_fresh(self, now: float) -> bool:
        return now < self.expires_at

    def age(self, now: float) -> float:
        return now - self.stored_at

    def beyond_stale(self, now: float, stale_max_age: float) -> bool:
        return not self.is_fresh(now) and now - self.expires_at > stale_max_age


class Peeked(NamedTuple):
    """An entry as seen by `TieredCache.peek_prefix`, and the tiers holding it."""

    entry: Entry
    tiers: List[str]  # "l1" and/or "l2"


def _prefix_upper_bound(prefix: str) -> str:
    """The smallest string greater than every string starting with
    `prefix` (for an indexed `key >= prefix AND key < bound` range scan;
    SQLite's default BINARY collation orders TEXT by code point)."""
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


class MemoryCache:
    """L1: in-process store, LRU-bounded by entry count. Thread-safe."""

    def __init__(
        self,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        stale_max_age: float = DEFAULT_STALE_MAX_AGE_SECONDS,
        time_fn: Callable[[], float] = time.time,
    ):
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self.max_entries = max_entries
        self.stale_max_age = stale_max_age
        self._now = time_fn
        self._store: "OrderedDict[str, Entry]" = OrderedDict()
        self._lock = threading.Lock()

    def lookup(self, key: str) -> Optional[Entry]:
        """The entry under `key` - fresh or stale - or None if there is
        none, or it expired more than `stale_max_age` ago (dropped then)."""
        now = self._now()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            if entry.beyond_stale(now, self.stale_max_age):
                del self._store[key]
                return None
            self._store.move_to_end(key)  # reading refreshes LRU recency
            return entry

    def peek_prefix(self, prefix: str) -> Dict[str, Entry]:
        """Every entry whose key starts with `prefix`, fresh or stale
        (entries beyond their stale allowance are left out). Read-only:
        LRU recency is not touched and nothing is dropped."""
        now = self._now()
        with self._lock:
            return {
                key: entry
                for key, entry in self._store.items()
                if key.startswith(prefix) and not entry.beyond_stale(now, self.stale_max_age)
            }

    def set_entry(self, key: str, entry: Entry) -> None:
        with self._lock:
            self._store[key] = entry
            self._store.move_to_end(key)
            while len(self._store) > self.max_entries:
                self._store.popitem(last=False)  # least recently used

    def set(self, key: str, value: Any, ttl_seconds: float) -> Entry:
        now = self._now()
        entry = Entry(value, stored_at=now, expires_at=now + ttl_seconds)
        self.set_entry(key, entry)
        return entry

    def delete(self, key: str) -> bool:
        with self._lock:
            return self._store.pop(key, None) is not None

    def clear(self) -> int:
        with self._lock:
            count = len(self._store)
            self._store.clear()
            return count

    def stats(self) -> dict:
        with self._lock:
            return {"backend": "memory", "entries": len(self._store), "max_entries": self.max_entries}


class DiskCache:
    """L2: SQLite-backed store, LRU-bounded by total stored bytes.
    Persists across restarts (`path=":memory:"` for a throwaway one).
    Thread-safe (one connection + lock, WAL).

    Values are pickled. LRU recency uses a monotonic access counter
    rather than wall-clock time, because accesses within timer resolution
    would tie and make eviction order arbitrary. Entries more than
    `stale_max_age` past their expiry are swept on writes and dropped on
    reads; expiry times are persisted, so a restart never revives an
    expired entry as fresh (it comes back stale at most)."""

    def __init__(
        self,
        path: str,
        max_bytes: int = DEFAULT_DISK_MAX_MB * 1024 * 1024,
        stale_max_age: float = DEFAULT_STALE_MAX_AGE_SECONDS,
        time_fn: Callable[[], float] = time.time,
    ):
        self.path = path
        self.max_bytes = max_bytes
        self.stale_max_age = stale_max_age
        self._now = time_fn
        self._lock = threading.Lock()
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        (version,) = self._conn.execute("PRAGMA user_version").fetchone()
        (existing,) = self._conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'cache'"
        ).fetchone()
        if existing and version != SCHEMA_VERSION:
            logger.warning(
                "cache file %s has schema version %s, expected %s: rebuilding it (entries dropped)",
                path, version, SCHEMA_VERSION,
            )
            self._conn.execute("DROP TABLE cache")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS cache (
                   key TEXT PRIMARY KEY,
                   value BLOB NOT NULL,
                   size INTEGER NOT NULL,
                   stored_at REAL NOT NULL,
                   expires_at REAL NOT NULL,
                   access_seq INTEGER NOT NULL
               )"""
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache(expires_at)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_cache_access ON cache(access_seq)")
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        (seq,) = self._conn.execute("SELECT MAX(access_seq) FROM cache").fetchone()
        self._seq = seq or 0

    def lookup(self, key: str) -> Optional[Entry]:
        now = self._now()
        with self._lock:
            row = self._conn.execute(
                "SELECT value, stored_at, expires_at FROM cache WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            blob, stored_at, expires_at = row
            entry = Entry(pickle.loads(blob), stored_at=stored_at, expires_at=expires_at)
            if entry.beyond_stale(now, self.stale_max_age):
                self._conn.execute("DELETE FROM cache WHERE key = ?", (key,))
                return None
            self._seq += 1
            self._conn.execute("UPDATE cache SET access_seq = ? WHERE key = ?", (self._seq, key))
            return entry

    def peek_prefix(self, prefix: str) -> Dict[str, Entry]:
        """Every entry whose key starts with `prefix`, fresh or stale
        (entries beyond their stale allowance are left out). Read-only:
        `access_seq` is not touched and nothing is deleted. An indexed
        range scan on the primary key."""
        now = self._now()
        if prefix:
            query = "SELECT key, value, stored_at, expires_at FROM cache WHERE key >= ? AND key < ?"
            params: tuple = (prefix, _prefix_upper_bound(prefix))
        else:
            query, params = "SELECT key, value, stored_at, expires_at FROM cache", ()
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        found = {}
        for key, blob, stored_at, expires_at in rows:
            entry = Entry(pickle.loads(blob), stored_at=stored_at, expires_at=expires_at)
            if not entry.beyond_stale(now, self.stale_max_age):
                found[key] = entry
        return found

    def set_entry(self, key: str, entry: Entry) -> None:
        blob = pickle.dumps(entry.value, protocol=pickle.HIGHEST_PROTOCOL)
        now = self._now()
        with self._lock:
            self._seq += 1
            self._conn.execute(
                "INSERT OR REPLACE INTO cache (key, value, size, stored_at, expires_at, access_seq)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (key, blob, len(blob), entry.stored_at, entry.expires_at, self._seq),
            )
            # Maintenance on every write: sweep entries beyond their stale
            # allowance, then enforce the byte bound by evicting LRU entries.
            self._conn.execute("DELETE FROM cache WHERE expires_at + ? <= ?", (self.stale_max_age, now))
            while True:
                total, count = self._conn.execute("SELECT COALESCE(SUM(size), 0), COUNT(*) FROM cache").fetchone()
                if total <= self.max_bytes or count <= 1:
                    break
                self._conn.execute(
                    "DELETE FROM cache WHERE key = (SELECT key FROM cache ORDER BY access_seq ASC LIMIT 1)"
                )

    def set(self, key: str, value: Any, ttl_seconds: float) -> Entry:
        now = self._now()
        entry = Entry(value, stored_at=now, expires_at=now + ttl_seconds)
        self.set_entry(key, entry)
        return entry

    def delete(self, key: str) -> bool:
        with self._lock:
            return self._conn.execute("DELETE FROM cache WHERE key = ?", (key,)).rowcount > 0

    def clear(self) -> int:
        with self._lock:
            (count,) = self._conn.execute("SELECT COUNT(*) FROM cache").fetchone()
            self._conn.execute("DELETE FROM cache")
            return count

    def stats(self) -> dict:
        with self._lock:
            total, count = self._conn.execute("SELECT COALESCE(SUM(size), 0), COUNT(*) FROM cache").fetchone()
            return {
                "backend": "sqlite",
                "path": self.path,
                "entries": count,
                "bytes": total,
                "max_bytes": self.max_bytes,
            }

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class TieredCache:
    """L1 memory over L2 disk: read L1 → L2 (promoting a hit into L1 with
    its original expiry) → miss; write through to both. The object
    `stock_router` uses; both tiers read this object's `_now`, so tests
    patch the clock in one place."""

    def __init__(
        self,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        disk_path: Optional[str] = ":memory:",
        disk_max_bytes: int = DEFAULT_DISK_MAX_MB * 1024 * 1024,
        stale_max_age: float = DEFAULT_STALE_MAX_AGE_SECONDS,
        time_fn: Callable[[], float] = time.time,
    ):
        """`disk_path=None` or `disk_max_bytes=0` runs L1-only. A disk tier
        that cannot be opened is reported (logged, `l2.enabled: false`)
        and the cache runs L1-only as well - never raises."""
        self._now = time_fn
        self.stale_max_age = stale_max_age
        shared_clock = lambda: self._now()  # noqa: E731 - both tiers follow later patches of _now
        self.memory = MemoryCache(max_entries=max_entries, stale_max_age=stale_max_age, time_fn=shared_clock)
        self.disk: Optional[DiskCache] = None
        self.disk_error: Optional[str] = None
        self._disk_failures = 0
        self.disk_errors = 0
        if disk_path is not None and disk_max_bytes > 0:
            try:
                self.disk = DiskCache(
                    path=disk_path, max_bytes=disk_max_bytes, stale_max_age=stale_max_age, time_fn=shared_clock
                )
            except Exception as exc:  # noqa: BLE001 - the disk tier is optional
                self.disk_error = f"{type(exc).__name__}: {exc}"
                logger.warning("disk cache %s unavailable, running memory-only: %s", disk_path, self.disk_error)
        else:
            self.disk_error = "disabled"
        self._lock = threading.Lock()
        self._inflight: Dict[str, Tuple[threading.Lock, int]] = {}
        self.hits = 0
        self.misses = 0
        self.stale = 0
        self.promotions = 0

    # -- the disk tier, guarded ------------------------------------------------
    def _on_disk(self, operation: str, fn: Callable[[DiskCache], Any], default: Any = None) -> Any:
        """Run `fn(disk)` if L2 is enabled; any failure is logged, counted,
        and answered with `default`. After DISK_ERROR_LIMIT consecutive
        failures L2 is switched off for the rest of the process."""
        disk = self.disk
        if disk is None:
            return default
        try:
            result = fn(disk)
        except Exception as exc:  # noqa: BLE001 - L2 must never fail a request
            with self._lock:
                self.disk_errors += 1
                self._disk_failures += 1
                failures = self._disk_failures
            logger.warning("disk cache %s failed (%s): %s", operation, failures, exc)
            if failures >= DISK_ERROR_LIMIT:
                self.disk_error = f"disabled after {failures} consecutive failures: {type(exc).__name__}: {exc}"
                self.disk = None
                logger.error("disk cache switched off, running memory-only: %s", self.disk_error)
                try:
                    disk.close()
                except Exception:  # noqa: BLE001
                    pass
            return default
        with self._lock:
            self._disk_failures = 0
        return result

    # -- reads / writes ------------------------------------------------------
    def lookup(self, key: str) -> Optional[Entry]:
        """The entry under `key` from either tier - fresh or stale - or
        None. A disk hit is promoted into memory with its original clock.
        Does not touch the counters: the caller reports what it actually
        served with `record`."""
        entry = self.memory.lookup(key)
        if entry is not None:
            return entry
        entry = self._on_disk("lookup", lambda disk: disk.lookup(key))
        if entry is not None:
            self.memory.set_entry(key, entry)  # promote, same expiry
            with self._lock:
                self.promotions += 1
        return entry

    def get_fresh(self, key: str) -> Optional[Entry]:
        """`lookup`, but only a fresh entry counts."""
        entry = self.lookup(key)
        return entry if entry is not None and entry.is_fresh(self._now()) else None

    def peek_prefix(self, prefix: str) -> Dict[str, Peeked]:
        """Every entry whose key starts with `prefix`, from both tiers,
        with the tier(s) holding it - for inspection only. Changes
        nothing: no LRU recency, no promotion, no counters, no deletion.
        Where both tiers hold a key, L1's entry is reported (it is the
        one `lookup` would serve). A failing disk tier is handled like
        every other L2 operation: reported as L1-only, counted, logged."""
        memory = self.memory.peek_prefix(prefix)
        disk = self._on_disk("peek", lambda d: d.peek_prefix(prefix), default={}) or {}
        found: Dict[str, Peeked] = {}
        for key in sorted(set(memory) | set(disk)):
            tiers = [tier for tier, held in (("l1", memory), ("l2", disk)) if key in held]
            found[key] = Peeked(memory.get(key) or disk[key], tiers)
        return found

    def set(self, key: str, value: Any, ttl_seconds: float) -> Entry:
        now = self._now()
        entry = Entry(value, stored_at=now, expires_at=now + ttl_seconds)
        self.memory.set_entry(key, entry)
        self._on_disk("set", lambda disk: disk.set_entry(key, entry))
        return entry

    def delete(self, key: str) -> bool:
        in_memory = self.memory.delete(key)
        on_disk = self._on_disk("delete", lambda disk: disk.delete(key), default=False)
        return in_memory or on_disk

    def clear(self) -> dict:
        """Empty both tiers and reset the counters; returns what each
        tier held (`l2` is 0 when the disk tier is off)."""
        counts = {"l1": self.memory.clear(), "l2": self._on_disk("clear", lambda disk: disk.clear(), default=0)}
        with self._lock:
            self.hits = self.misses = self.stale = self.promotions = 0
        return counts

    def record(self, outcome: str) -> None:
        """Count one lookup outcome: HIT, MISS or STALE."""
        with self._lock:
            if outcome == "HIT":
                self.hits += 1
            elif outcome == "MISS":
                self.misses += 1
            elif outcome == "STALE":
                self.stale += 1
            else:
                raise ValueError(f"unknown cache outcome {outcome!r}")

    def stats(self) -> dict:
        with self._lock:
            counters = {
                "hits": self.hits,
                "misses": self.misses,
                "stale": self.stale,
                "promotions": self.promotions,
            }
        l2 = self._on_disk("stats", lambda disk: disk.stats())
        if l2 is None:
            l2 = {"backend": "sqlite", "enabled": False, "reason": self.disk_error or "unavailable"}
        else:
            l2 = {**l2, "enabled": True}
        if self.disk_errors:
            l2["errors"] = self.disk_errors
        return {**counters, "l1": self.memory.stats(), "l2": l2}

    def close(self) -> None:
        self._on_disk("close", lambda disk: disk.close())
        self.disk = None

    # -- single-flight -------------------------------------------------------
    @contextmanager
    def single_flight(self, key: str) -> Iterator[None]:
        """Hold the per-key lock for the duration of the block. The lock
        is created on demand and dropped when the last holder leaves, so
        the table never grows with the key space."""
        with self._lock:
            lock, holders = self._inflight.get(key, (threading.Lock(), 0))
            self._inflight[key] = (lock, holders + 1)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._lock:
                lock, holders = self._inflight[key]
                if holders == 1:
                    del self._inflight[key]
                else:
                    self._inflight[key] = (lock, holders - 1)
