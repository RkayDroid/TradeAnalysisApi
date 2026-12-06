"""The upstream result cache.

Part 1 - `cache.py` on its own, with a fake clock: freshness and stale
retention per tier, LRU eviction (entries in L1, bytes in L2), the
tiered read path (L1 -> L2 -> miss, promotion with the original expiry),
write-through, persistence across a "restart" (a new cache on the same
SQLite file), counters, single-flight.

Part 2 - the cache behind the endpoints: what is a HIT, for how long
(snapshot / open window / closed window / unknown symbol), stale-if-error
when the budget is gone or Yahoo fails, the alias memo across endpoints,
L1 emptied mid-flight (the "restart" case served from L2), `X-Cache` on
composite responses, `/status`, and that concurrent misses make one
upstream call. Budget accounting (`_limiter.remaining()`) and the fake's
call log are the oracles: the cache is invisible in the JSON.
"""

import sqlite3
import threading
import time
from datetime import timedelta

import pandas as pd
import pytest
from yfinance.exceptions import YFRateLimitError

import stock_router
from cache import DiskCache, MemoryCache, TieredCache, _prefix_upper_bound, env_seconds
from tests.conftest import EXCHANGE_TZ, TODAY, FakeClock
from tests.test_dotted_tickers import _dash_only
from tests.test_snapshot_endpoint import AAPL_INFO
from tests.test_watchlist import KNOWN, _create
from tests.test_window_rule import FRIDAY, get

SNAPSHOT_TTL = stock_router.SNAPSHOT_TTL_SECONDS
OPEN_TTL = stock_router.OPEN_WINDOW_TTL_SECONDS
CLOSED_TTL = stock_router.CLOSED_WINDOW_TTL_SECONDS
NEGATIVE_TTL = stock_router.NEGATIVE_TTL_SECONDS
STALE_MAX_AGE = stock_router.STALE_MAX_AGE_SECONDS


def calls():
    return stock_router.yf.Ticker.calls


# ==========================================================================
# Part 1: the store on its own
# ==========================================================================
@pytest.fixture
def tiered():
    clock = FakeClock()
    cache = TieredCache(max_entries=3, disk_path=":memory:", stale_max_age=100, time_fn=clock)
    yield cache, clock
    cache.close()


@pytest.mark.parametrize("tier", ["memory", "disk", "tiered"])
def test_entry_is_fresh_until_its_ttl_then_stale_then_gone(tiered, tier):
    whole, clock = tiered
    cache = {"memory": whole.memory, "disk": whole.disk, "tiered": whole}[tier]
    cache.set("k", "v", ttl_seconds=10)

    assert cache.lookup("k").is_fresh(clock())
    clock.advance(9.999)
    assert cache.lookup("k").is_fresh(clock())

    clock.advance(0.001)  # exactly at expiry: stale
    stale = cache.lookup("k")
    assert stale is not None and stale.value == "v" and not stale.is_fresh(clock())
    assert stale.age(clock()) == pytest.approx(10)

    clock.advance(100)  # stale_max_age past expiry: still there
    assert cache.lookup("k") is not None
    clock.advance(0.001)
    assert cache.lookup("k") is None, "beyond the stale allowance the entry is dropped"
    assert whole.memory.stats()["entries"] == 0 and whole.disk.stats()["entries"] == 0


def test_get_fresh_serves_only_fresh_entries(tiered):
    cache, clock = tiered
    cache.set("k", "v", ttl_seconds=10)
    assert cache.get_fresh("k").value == "v"
    clock.advance(10)
    assert cache.get_fresh("k") is None
    assert cache.lookup("k") is not None, "still available for stale-if-error"


def test_a_stored_none_is_a_value_not_a_miss(tiered):
    cache, _ = tiered
    cache.set("k", None, ttl_seconds=10)
    entry = cache.get_fresh("k")
    assert entry is not None and entry.value is None


def test_write_through_and_promotion_keep_the_original_expiry(tiered):
    cache, clock = tiered
    cache.set("k", "v", ttl_seconds=10)
    assert cache.disk.lookup("k") is not None, "writes go to both tiers"

    clock.advance(6)
    cache.memory.clear()  # what a restart does to L1
    promoted = cache.get_fresh("k")
    assert promoted is not None and promoted.value == "v"
    assert cache.stats()["promotions"] == 1
    assert cache.memory.lookup("k") is not None, "the disk hit was promoted into memory"

    clock.advance(4)  # 10s after the original store: expired in BOTH tiers
    assert cache.get_fresh("k") is None, "promotion must not extend an entry's life"


def test_l1_eviction_by_entries_and_that_reads_refresh_recency(tiered):
    cache, _ = tiered
    for key in "abc":
        cache.memory.set(key, key, ttl_seconds=10)
    cache.memory.lookup("a")  # a is now the most recently used
    cache.memory.set("d", "d", ttl_seconds=10)  # bound is 3: evict the LRU, which is b

    assert cache.memory.lookup("b") is None
    assert [k for k in "acd" if cache.memory.lookup(k) is not None] == list("acd")
    assert cache.memory.stats()["entries"] == 3


def test_l2_eviction_by_bytes_and_that_reads_refresh_recency():
    clock = FakeClock()
    disk = DiskCache(":memory:", max_bytes=100, stale_max_age=100, time_fn=clock)
    payload = "x" * 20  # pickles to ~35 bytes: the bound holds two, not three
    for key in "abc":
        disk.set(key, payload, ttl_seconds=10)
        disk.lookup("a")  # keep a recent

    assert disk.lookup("a") is not None
    assert disk.lookup("b") is None, "least recently used went when the byte bound was hit"
    stats = disk.stats()
    assert stats["entries"] == 2 and 0 < stats["bytes"] <= 100


def test_restart_revives_fresh_and_stale_entries_but_nothing_beyond(tmp_path):
    path = str(tmp_path / "cache.sqlite")
    clock = FakeClock()
    first = TieredCache(max_entries=8, disk_path=path, stale_max_age=100, time_fn=clock)
    first.set("fresh", 1, ttl_seconds=1000)
    first.set("stale", 2, ttl_seconds=10)
    first.set("gone", 3, ttl_seconds=1)
    first.close()

    clock.advance(50)  # "stale" expired 40s ago, "gone" 49s... both within 100
    second = TieredCache(max_entries=8, disk_path=path, stale_max_age=100, time_fn=clock)
    assert second.get_fresh("fresh").value == 1
    assert second.get_fresh("stale") is None
    assert second.lookup("stale").value == 2, "expired before the restart: back as stale, never fresh"

    clock.advance(70)  # now "gone" is 119s past expiry
    assert second.lookup("gone") is None
    second.close()


def test_set_overwrites_and_resets_the_clock(tiered):
    cache, clock = tiered
    cache.set("k", 1, ttl_seconds=10)
    clock.advance(8)
    cache.set("k", 2, ttl_seconds=10)
    clock.advance(8)
    assert cache.get_fresh("k").value == 2


def test_counters_stats_shape_and_clear(tiered):
    cache, _ = tiered
    cache.set("k", 1, ttl_seconds=10)
    for outcome in ("HIT", "HIT", "MISS", "STALE"):
        cache.record(outcome)
    assert cache.stats() == {
        "hits": 2,
        "misses": 1,
        "stale": 1,
        "promotions": 0,
        "l1": {"backend": "memory", "entries": 1, "max_entries": 3},
        "l2": {"backend": "sqlite", "path": ":memory:", "entries": 1, "enabled": True,
               "bytes": cache.disk.stats()["bytes"], "max_bytes": cache.disk.max_bytes},
    }
    assert cache.stats()["l2"]["bytes"] > 0
    with pytest.raises(ValueError):
        cache.record("WHATEVER")

    assert cache.clear() == {"l1": 1, "l2": 1}
    stats = cache.stats()
    assert (stats["hits"], stats["misses"], stats["stale"], stats["promotions"]) == (0, 0, 0, 0)
    assert stats["l1"]["entries"] == 0 and stats["l2"]["entries"] == 0
    assert cache.delete("k") is False


def test_delete_removes_from_both_tiers(tiered):
    cache, _ = tiered
    cache.set("k", 1, ttl_seconds=10)
    assert cache.delete("k") is True
    assert cache.lookup("k") is None and cache.disk.lookup("k") is None


def test_max_entries_must_be_positive():
    with pytest.raises(ValueError):
        MemoryCache(max_entries=0)


# --- the disk tier must never fail a request ------------------------------
def test_a_cache_file_from_the_pre_reset_schema_is_rebuilt(tmp_path, caplog):
    """The pre-reset cache wrote the same file with a table lacking
    `stored_at`; opening it must rebuild the table, not blow up later."""
    import sqlite3

    path = str(tmp_path / "market_watch_cache.sqlite")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE cache (key TEXT PRIMARY KEY, value BLOB NOT NULL, size INTEGER NOT NULL,"
        " expires_at REAL NOT NULL, access_seq INTEGER NOT NULL)"
    )
    conn.execute("INSERT INTO cache VALUES ('old', X'00', 1, 9e12, 1)")
    conn.commit()
    conn.close()

    with caplog.at_level("WARNING", logger="cache"):
        cache = TieredCache(max_entries=8, disk_path=path)
    assert "rebuilding" in caplog.text
    assert cache.lookup("old") is None
    cache.set("k", "v", ttl_seconds=10)
    assert cache.disk.lookup("k").value == "v"
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone() == (2,)
    cache.close()

    reopened = TieredCache(max_entries=8, disk_path=path)  # same version now: nothing dropped
    assert reopened.get_fresh("k").value == "v"
    reopened.close()


def test_an_unopenable_disk_tier_means_memory_only_not_an_error(tmp_path, caplog):
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("a file where the directory should be")
    with caplog.at_level("WARNING", logger="cache"):
        cache = TieredCache(max_entries=8, disk_path=str(blocked / "cache.sqlite"))

    assert cache.disk is None and "memory-only" in caplog.text
    cache.set("k", "v", ttl_seconds=10)
    assert cache.get_fresh("k").value == "v"
    assert cache.stats()["l2"]["enabled"] is False
    assert cache.clear() == {"l1": 1, "l2": 0}


def test_disk_failures_are_tolerated_then_switch_the_tier_off(tiered, caplog):
    cache, _ = tiered
    cache.set("k", "v", ttl_seconds=10)
    cache.disk._conn.close()  # simulate the file going away / locked / corrupt

    with caplog.at_level("WARNING", logger="cache"):
        assert cache.get_fresh("k").value == "v", "L1 still answers"
        cache.memory.clear()
        assert cache.lookup("k") is None, "an L2 failure reads as a miss, no exception"
        cache.set("k2", "v2", ttl_seconds=10)  # failure 2: the write goes to L1 only
        assert cache.get_fresh("k2").value == "v2"
        cache.memory.clear()
        assert cache.lookup("k2") is None  # failure 3
    assert cache.disk is None, "switched off after DISK_ERROR_LIMIT consecutive failures"
    stats = cache.stats()
    assert stats["l2"]["enabled"] is False and "3 consecutive failures" in stats["l2"]["reason"]
    assert stats["l2"]["errors"] == 3
    cache.set("k3", "v3", ttl_seconds=10)
    assert cache.get_fresh("k3").value == "v3", "memory-only from here on"


def test_disk_max_bytes_zero_runs_memory_only():
    cache = TieredCache(max_entries=8, disk_path=":memory:", disk_max_bytes=0)
    assert cache.disk is None
    assert cache.stats()["l2"] == {"backend": "sqlite", "enabled": False, "reason": "disabled"}
    cache.set("k", "v", ttl_seconds=10)
    assert cache.get_fresh("k").value == "v"
    assert cache.delete("k") is True and cache.lookup("k") is None


def test_single_flight_serialises_holders_of_one_key_and_cleans_up(tiered):
    cache, _ = tiered
    inside = []
    overlap = []
    barrier = threading.Barrier(4)

    def worker(key):
        barrier.wait()
        with cache.single_flight(key):
            inside.append(key)
            overlap.append(sum(1 for k in inside if k == key))
            time.sleep(0.02)
            inside.remove(key)

    threads = [threading.Thread(target=worker, args=(k,)) for k in ("a", "a", "a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert max(overlap) == 1, "never two holders of the same key at once"
    assert cache._inflight == {}, "locks are dropped when the last holder leaves"


def test_env_seconds_parsing(monkeypatch):
    monkeypatch.setenv("MWL_X", "12.5")
    assert env_seconds("MWL_X", 1) == 12.5
    monkeypatch.setenv("MWL_X", "  ")
    assert env_seconds("MWL_X", 1) == 1.0
    monkeypatch.setenv("MWL_X", "abc")
    assert env_seconds("MWL_X", 1) == 1.0
    monkeypatch.setenv("MWL_X", "-5")
    assert env_seconds("MWL_X", 1) == 1.0
    monkeypatch.delenv("MWL_X")
    assert env_seconds("MWL_X", 7) == 7.0


# --- peek_prefix: read-only listing (/status/{symbol}) ---------------------
KEYS = ["AAPL:info", "AAPL:insights", "AAPL:chart:1d:a:b", "AAPLX:info", "AAPL;odd", "AAP:info", "BRK.B:info"]
AAPL_KEYS = {"AAPL:info", "AAPL:insights", "AAPL:chart:1d:a:b"}


def test_prefix_upper_bound():
    assert _prefix_upper_bound("AAPL:") == "AAPL;"
    inside = [k for k in KEYS if "AAPL:" <= k < _prefix_upper_bound("AAPL:")]
    assert set(inside) == AAPL_KEYS, "the range scan is exactly startswith()"


@pytest.mark.parametrize("tier", ["memory", "disk"])
def test_peek_prefix_lists_exactly_the_prefix_fresh_and_stale(tiered, tier):
    whole, clock = tiered
    cache = {"memory": MemoryCache(max_entries=50, stale_max_age=100, time_fn=clock), "disk": whole.disk}[tier]
    for key in KEYS:
        cache.set(key, key.upper(), ttl_seconds=10)
    clock.advance(50)  # all expired, within the stale allowance

    found = cache.peek_prefix("AAPL:")

    assert set(found) == AAPL_KEYS
    assert found["AAPL:info"].value == "AAPL:INFO" and not found["AAPL:info"].is_fresh(clock())


@pytest.mark.parametrize("tier", ["memory", "disk"])
def test_peek_prefix_leaves_out_but_does_not_delete_entries_beyond_stale(tiered, tier):
    whole, clock = tiered
    cache = {"memory": whole.memory, "disk": whole.disk}[tier]
    cache.set("AAPL:info", 1, ttl_seconds=10)
    clock.advance(10 + 100 + 1)

    assert cache.peek_prefix("AAPL:") == {}
    assert cache.stats()["entries"] == 1, "peeking never deletes (lookup / writes do)"


def test_peek_prefix_does_not_touch_memory_recency(tiered):
    cache, _ = tiered
    for key in ("a:1", "b:1", "b:2"):  # a:1 is the least recently used
        cache.memory.set(key, key, ttl_seconds=10)
    cache.memory.peek_prefix("a:")  # a lookup("a:1") here would make b:1 the LRU
    cache.memory.set("c:1", "c:1", ttl_seconds=10)  # bound is 3: evicts the LRU

    assert cache.memory.lookup("a:1") is None, "a:1 was still the least recently used"
    assert cache.memory.lookup("b:1") is not None


def test_peek_prefix_does_not_touch_disk_recency(tiered):
    cache, _ = tiered
    for key in ("a:1", "a:2"):
        cache.disk.set(key, key, ttl_seconds=10)
    before = cache.disk._conn.execute("SELECT key, access_seq FROM cache ORDER BY key").fetchall()

    cache.disk.peek_prefix("a:")

    assert cache.disk._conn.execute("SELECT key, access_seq FROM cache ORDER BY key").fetchall() == before


def test_tiered_peek_reports_tiers_and_never_promotes(tiered):
    cache, _ = tiered
    cache.set("AAPL:info", "both", ttl_seconds=10)
    cache.memory.set("AAPL:insights", "memory only", ttl_seconds=10)
    cache.disk.set("AAPL:alias", "disk only", ttl_seconds=10)
    counters = {k: cache.stats()[k] for k in ("hits", "misses", "stale", "promotions")}

    found = cache.peek_prefix("AAPL:")

    assert {key: p.tiers for key, p in found.items()} == {
        "AAPL:alias": ["l2"],
        "AAPL:info": ["l1", "l2"],
        "AAPL:insights": ["l1"],
    }
    assert found["AAPL:alias"].entry.value == "disk only"
    assert cache.memory.lookup("AAPL:alias") is None, "a disk-only entry is not promoted by peeking"
    assert {k: cache.stats()[k] for k in counters} == counters


def test_tiered_peek_reports_the_l1_entry_when_the_tiers_differ(tiered):
    cache, _ = tiered
    cache.disk.set("AAPL:info", "old", ttl_seconds=10)
    cache.memory.set("AAPL:info", "new", ttl_seconds=10)  # e.g. an L2 write that failed

    assert cache.peek_prefix("AAPL:")["AAPL:info"].entry.value == "new", "what lookup would serve"


def test_tiered_peek_with_a_failing_disk_tier_reports_memory_only(tiered, monkeypatch, caplog):
    cache, _ = tiered
    cache.set("AAPL:info", 1, ttl_seconds=10)

    def broken(prefix):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cache.disk, "peek_prefix", broken)

    found = cache.peek_prefix("AAPL:")

    assert {key: p.tiers for key, p in found.items()} == {"AAPL:info": ["l1"]}
    assert cache.stats()["l2"]["errors"] == 1


# ==========================================================================
# Part 2: the cache behind the endpoints
# ==========================================================================
# --- snapshot -------------------------------------------------------------
def test_snapshot_is_fresh_for_its_ttl_then_refetched(client, fake_yfinance, cache_clock):
    fake_yfinance.info_payload = AAPL_INFO
    before = stock_router._limiter.remaining()

    assert client.get("/stock/AAPL").headers["X-Cache"] == "MISS"
    cache_clock.advance(SNAPSHOT_TTL - 1)
    assert client.get("/stock/AAPL").headers["X-Cache"] == "HIT"
    assert before - stock_router._limiter.remaining() == 2

    cache_clock.advance(1)  # expired
    assert client.get("/stock/AAPL").headers["X-Cache"] == "MISS"
    assert before - stock_router._limiter.remaining() == 4


def test_snapshot_cache_is_per_symbol_and_case_insensitive(client, fake_yfinance):
    fake_yfinance.info_for = dict(KNOWN)
    before = stock_router._limiter.remaining()

    assert client.get("/stock/aapl").headers["X-Cache"] == "MISS"
    assert client.get("/stock/AAPL").headers["X-Cache"] == "HIT"
    assert client.get("/stock/MSFT").headers["X-Cache"] == "MISS"
    assert before - stock_router._limiter.remaining() == 4


def test_unknown_symbol_is_negatively_cached(client, fake_yfinance, cache_clock):
    before = stock_router._limiter.remaining()

    assert client.get("/stock/NOPE").status_code == 404
    assert client.get("/stock/NOPE").status_code == 404
    assert before - stock_router._limiter.remaining() == 2, "the second 404 costs nothing"

    cache_clock.advance(NEGATIVE_TTL)
    fake_yfinance.info_for = {"NOPE": dict(AAPL_INFO, symbol="NOPE")}  # listed in the meantime
    resp = client.get("/stock/NOPE")
    assert resp.status_code == 200 and resp.headers["X-Cache"] == "MISS"
    assert before - stock_router._limiter.remaining() == 4


# --- chart windows --------------------------------------------------------
def test_rolling_window_is_fresh_for_the_open_ttl_only(client, market, cache_clock):
    assert get(client, "WEEK").headers["X-Cache"] == "MISS"
    cache_clock.advance(OPEN_TTL - 1)
    assert get(client, "WEEK").headers["X-Cache"] == "HIT"
    cache_clock.advance(1)
    assert get(client, "WEEK").headers["X-Cache"] == "MISS"
    assert len(calls()) == 2


def test_window_ending_before_today_is_fresh_for_a_day(client, market, cache_clock):
    assert get(client, "WEEK", FRIDAY).headers["X-Cache"] == "MISS"
    cache_clock.advance(OPEN_TTL)
    assert get(client, "WEEK", FRIDAY).headers["X-Cache"] == "HIT", "a closed window outlives the open TTL"
    cache_clock.advance(CLOSED_TTL - OPEN_TTL - 1)
    assert get(client, "WEEK", FRIDAY).headers["X-Cache"] == "HIT"
    cache_clock.advance(1)
    assert get(client, "WEEK", FRIDAY).headers["X-Cache"] == "MISS"
    assert len(calls()) == 2


def test_window_ending_today_or_yesterday(client, market, clock, cache_clock):
    now = clock(pd.Timestamp(f"{TODAY} 14:00", tz=EXCHANGE_TZ))
    today = now.tz_convert("UTC").date()

    get(client, "WEEK", today)
    get(client, "WEEK", today - timedelta(days=1))
    cache_clock.advance(OPEN_TTL)

    assert get(client, "WEEK", today).headers["X-Cache"] == "MISS", "reaches today: open TTL"
    assert get(client, "WEEK", today - timedelta(days=1)).headers["X-Cache"] == "HIT", "ended yesterday: closed"


def test_each_period_and_date_is_its_own_entry(client, market):
    for period in ("DAY", "WEEK", "MONTH"):
        assert get(client, period).headers["X-Cache"] == "MISS"
    assert get(client, "WEEK", FRIDAY).headers["X-Cache"] == "MISS"
    assert get(client, "WEEK", FRIDAY - timedelta(days=7)).headers["X-Cache"] == "MISS"
    assert len(calls()) == 5
    for period in ("DAY", "WEEK", "MONTH"):
        assert get(client, period).headers["X-Cache"] == "HIT"
    assert len(calls()) == 5


def test_rolling_key_moves_on_with_the_date(client, market, clock, cache_clock):
    clock(pd.Timestamp(f"{TODAY - timedelta(days=1)} 14:00", tz=EXCHANGE_TZ))
    assert get(client, "WEEK").headers["X-Cache"] == "MISS"
    assert get(client, "WEEK").headers["X-Cache"] == "HIT"

    clock(pd.Timestamp(f"{TODAY} 14:00", tz=EXCHANGE_TZ))  # a new day, the entry is still fresh...
    assert get(client, "WEEK").headers["X-Cache"] == "MISS", "...but yesterday's window is not today's"
    assert len(calls()) == 2


def test_cached_window_gives_the_same_response_as_the_live_one(client, market):
    first = get(client, "YEAR", FRIDAY)
    second = get(client, "YEAR", FRIDAY)
    assert first.headers["X-Cache"] == "MISS" and second.headers["X-Cache"] == "HIT"
    assert first.json() == second.json()
    assert get(client, "HALF_YEAR", FRIDAY).json() != first.json(), "a different period is not served from it"


def test_multi_date_request_is_hit_only_when_every_date_is(client, market):
    get(client, "WEEK", FRIDAY)
    other = FRIDAY - timedelta(days=14)

    mixed = get(client, "WEEK", FRIDAY, other)
    assert mixed.headers["X-Cache"] == "MISS" and len(calls()) == 2
    assert get(client, "WEEK", other, FRIDAY).headers["X-Cache"] == "HIT"
    assert len(calls()) == 2


def test_empty_window_is_negatively_cached(client, market, cache_clock):
    before_listing = market.sessions[0] - timedelta(days=30)
    assert get(client, "MONTH", before_listing).status_code == 404
    assert get(client, "MONTH", before_listing).status_code == 404
    assert len(calls()) == 1
    cache_clock.advance(NEGATIVE_TTL)
    get(client, "MONTH", before_listing)
    assert len(calls()) == 2


# --- stale-if-error -------------------------------------------------------
def test_stale_window_is_served_when_the_budget_is_exhausted(client, market, cache_clock, monkeypatch):
    live = get(client, "WEEK", FRIDAY)
    cache_clock.advance(CLOSED_TTL + 1)  # expired
    monkeypatch.setattr(stock_router._limiter, "max_calls", 0)

    resp = get(client, "WEEK", FRIDAY)

    assert resp.status_code == 200
    assert resp.headers["X-Cache"] == "STALE"
    assert resp.json() == live.json()
    assert len(calls()) == 1


def test_stale_window_is_served_when_yahoo_rate_limits_or_fails(client, fake_yfinance, market, cache_clock):
    live = get(client, "WEEK", FRIDAY)
    cache_clock.advance(CLOSED_TTL + 1)

    for failure in (YFRateLimitError(), RuntimeError("connection reset")):
        fake_yfinance.raise_on_history = failure
        resp = get(client, "WEEK", FRIDAY)
        assert resp.status_code == 200 and resp.headers["X-Cache"] == "STALE"
        assert resp.json() == live.json()
    assert len(calls()) == 3, "each attempt did try the upstream first"


def test_stale_snapshot_is_served_in_a_watchlist_view(client, fake_yfinance, cache_clock, monkeypatch):
    fake_yfinance.info_for = dict(KNOWN)
    wid = _create(client, symbols=["AAPL", "MSFT"])["watchListId"]
    live = client.get(f"/watchlist/{wid}")
    cache_clock.advance(SNAPSHOT_TTL + 1)
    monkeypatch.setattr(stock_router._limiter, "max_calls", 0)

    resp = client.get(f"/watchlist/{wid}")

    assert resp.status_code == 200 and resp.headers["X-Cache"] == "STALE"
    assert resp.json() == live.json()


def test_stale_entries_are_not_served_beyond_the_stale_allowance(client, market, cache_clock, monkeypatch):
    get(client, "WEEK", FRIDAY)
    cache_clock.advance(CLOSED_TTL + STALE_MAX_AGE + 1)
    monkeypatch.setattr(stock_router._limiter, "max_calls", 0)

    assert get(client, "WEEK", FRIDAY).status_code == 429


def test_without_a_cached_entry_errors_surface_as_before(client, fake_yfinance, market, monkeypatch):
    monkeypatch.setattr(stock_router._limiter, "max_calls", 0)
    assert get(client, "WEEK", FRIDAY).status_code == 429
    monkeypatch.setattr(stock_router._limiter, "max_calls", 10)
    fake_yfinance.raise_on_history = RuntimeError("boom")
    assert get(client, "WEEK", FRIDAY).status_code == 502
    assert stock_router.cache_stats()["l1"]["entries"] == 0, "failures are not cached"


def test_a_fresh_entry_is_served_even_when_the_budget_is_gone(client, market, monkeypatch):
    get(client, "WEEK", FRIDAY)
    monkeypatch.setattr(stock_router._limiter, "max_calls", 0)
    resp = get(client, "WEEK", FRIDAY)
    assert resp.status_code == 200 and resp.headers["X-Cache"] == "HIT"


def test_budget_running_out_mid_list_serves_stale_for_the_rest(client, market, cache_clock, monkeypatch):
    other = FRIDAY - timedelta(days=14)
    get(client, "WEEK", other)  # cached, will be stale
    cache_clock.advance(CLOSED_TTL + 1)
    stock_router._limiter._calls.clear()
    monkeypatch.setattr(stock_router._limiter, "max_calls", 1)  # one live call left

    resp = get(client, "WEEK", FRIDAY, other)

    assert resp.status_code == 200
    assert resp.headers["X-Cache"] == "STALE", "STALE wins over MISS: the client must know part of it is old"
    assert set(resp.json()["results"]) == {FRIDAY.isoformat(), other.isoformat()}


# --- alias memo -----------------------------------------------------------
def test_learned_dash_alias_is_used_by_both_endpoints(client, fake_yfinance, market):
    stock_router.yf.Ticker = _dash_only(fake_yfinance, market)
    fake_yfinance.info_for = {"BRK-B": dict(AAPL_INFO, symbol="BRK-B")}
    before = stock_router._limiter.remaining()

    assert get(client, "WEEK", ticker="BRK.B").status_code == 200  # learns BRK.B -> BRK-B (2 calls)
    snapshot = client.get("/stock/BRK.B")

    assert snapshot.status_code == 200 and snapshot.json()["symbol"] == "BRK-B"
    assert before - stock_router._limiter.remaining() == 2 + 2, "the snapshot skipped the dotted .info attempt"
    assert get(client, "DAY", ticker="BRK.B").json()["symbol"] == "BRK-B"
    assert [c["symbol"] for c in calls()] == ["BRK.B", "BRK-B", "BRK-B"]


def test_alias_learned_by_the_snapshot_is_used_by_the_chart(client, fake_yfinance, market):
    stock_router.yf.Ticker = _dash_only(fake_yfinance, market)
    fake_yfinance.info_for = {"BRK-B": dict(AAPL_INFO, symbol="BRK-B")}

    assert client.get("/stock/BRK.B").status_code == 200  # .info for BRK.B (empty) then BRK-B
    assert get(client, "WEEK", ticker="BRK.B").json()["symbol"] == "BRK-B"

    assert [c["symbol"] for c in calls()] == ["BRK-B"]


def test_aliased_symbol_with_no_bars_in_the_window_is_null_without_a_retry(client, fake_yfinance, market):
    stock_router.yf.Ticker = _dash_only(fake_yfinance, market)
    get(client, "WEEK", ticker="BRK.B")  # learns the alias
    before_listing = market.sessions[0] - timedelta(days=30)

    resp = get(client, "WEEK", FRIDAY, before_listing, ticker="BRK.B")

    assert resp.status_code == 200
    assert resp.json()["symbol"] == "BRK-B"
    assert resp.json()["results"][before_listing.isoformat()] is None
    assert [c["symbol"] for c in calls()] == ["BRK.B", "BRK-B", "BRK-B", "BRK-B"], "no dotted attempts after learning"


def test_exchange_suffix_symbols_learn_no_alias(client, market):
    get(client, "WEEK", ticker="SAP.DE")
    assert stock_router._known_alias("SAP.DE") is None
    assert stock_router.cache_stats()["l1"]["entries"] == 1


# --- X-Cache on composite responses, /status, single-flight ---------------
def test_watchlist_view_reports_hit_only_when_every_snapshot_is_cached(client, fake_yfinance):
    fake_yfinance.info_for = dict(KNOWN)
    wid = _create(client, symbols=["AAPL", "MSFT", "VTI"])["watchListId"]
    client.get("/stock/AAPL")
    client.get("/stock/MSFT")
    before = stock_router._limiter.remaining()

    partial = client.get(f"/watchlist/{wid}")
    full = client.get(f"/watchlist/{wid}")

    assert partial.headers["X-Cache"] == "MISS" and before - stock_router._limiter.remaining() == 2
    assert full.headers["X-Cache"] == "HIT"
    assert client.get("/stock/VTI").headers["X-Cache"] == "HIT", "the view filled the snapshot cache"


def test_put_view_uses_the_cache_too(client, fake_yfinance):
    fake_yfinance.info_for = dict(KNOWN)
    wid = _create(client, symbols=["AAPL"])["watchListId"]
    client.get(f"/watchlist/{wid}")

    resp = client.put("/watchlist", json={"watchListId": wid, "symbols": ["AAPL", "MSFT"]})

    assert resp.status_code == 200 and resp.headers["X-Cache"] == "MISS"  # MSFT was new
    resp = client.put("/watchlist", json={"watchListId": wid, "watchListName": "renamed"})
    assert resp.headers["X-Cache"] == "HIT"


def test_responses_without_upstream_lookups_carry_no_header(client, fake_yfinance):
    assert "X-Cache" not in client.post("/watchlist", json={"userId": "u1", "watchListName": "x"}).headers
    assert "X-Cache" not in client.get("/status").headers
    assert "X-Cache" not in get(client, "WEEK", "2026-13-01").headers  # 422 before any lookup
    wid = _create(client, symbols=[])["watchListId"]
    assert "X-Cache" not in client.get(f"/watchlist/{wid}").headers  # nothing to look up


def test_status_reports_cache_counters(client, fake_yfinance, market, cache_clock, monkeypatch):
    fake_yfinance.info_payload = AAPL_INFO
    client.get("/stock/AAPL")
    client.get("/stock/AAPL")
    get(client, "WEEK", FRIDAY)
    cache_clock.advance(CLOSED_TTL + 1)
    monkeypatch.setattr(stock_router._limiter, "max_calls", 0)
    get(client, "WEEK", FRIDAY)

    stats = client.get("/status").json()["cache"]

    assert (stats["hits"], stats["misses"], stats["stale"], stats["promotions"]) == (1, 2, 1, 0)
    # AAPL:info + AAPL:insights (one .info fetch writes both) + one chart window
    assert stats["l1"] == {
        "backend": "memory",
        "entries": 3,
        "max_entries": stock_router.CACHE_MAX_ENTRIES,
    }
    assert stats["l2"]["backend"] == "sqlite" and stats["l2"]["entries"] == 3
    assert 0 < stats["l2"]["bytes"] <= stats["l2"]["max_bytes"]


def test_cache_disabled_means_every_call_is_live_and_says_bypass(client, fake_yfinance, market, monkeypatch):
    monkeypatch.setattr(stock_router, "CACHE_ENABLED", False)
    stock_router.yf.Ticker = _dash_only(fake_yfinance, market)
    fake_yfinance.info_for = dict(KNOWN)
    before = stock_router._limiter.remaining()

    for _ in range(2):
        assert client.get("/stock/AAPL").headers["X-Cache"] == "BYPASS"
        assert get(client, "WEEK", FRIDAY, ticker="BRK.B").headers["X-Cache"] == "BYPASS"

    assert before - stock_router._limiter.remaining() == 2 * (2 + 2), "paid in full every time, alias not kept"
    stats = client.get("/status").json()["cache"]
    assert stats["enabled"] is False
    assert (stats["hits"], stats["misses"], stats["stale"], stats["l1"]["entries"]) == (0, 0, 0, 0)
    assert client.get("/stock/NOPE").status_code == 404


def test_l1_emptied_is_refilled_from_l2_without_an_upstream_call(client, fake_yfinance, market):
    """What a restart does (modulo the process): L1 gone, L2 still there."""
    stock_router.yf.Ticker = _dash_only(fake_yfinance, market)
    live = get(client, "WEEK", FRIDAY, ticker="BRK.B")
    before = stock_router._limiter.remaining()
    stock_router._cache.memory.clear()

    resp = get(client, "WEEK", FRIDAY, ticker="BRK.B")

    assert resp.headers["X-Cache"] == "HIT"
    assert resp.json() == live.json()
    assert resp.json()["symbol"] == "BRK-B", "DataFrame.attrs survive the SQLite round-trip"
    assert stock_router._limiter.remaining() == before
    assert client.get("/status").json()["cache"]["promotions"] == 1


def test_concurrent_misses_make_one_upstream_call(client, fake_yfinance):
    fake_yfinance.info_payload = AAPL_INFO
    started = threading.Barrier(5)

    class Slow(fake_yfinance):
        @property
        def info(self):
            time.sleep(0.05)  # long enough for every thread to be in the miss path
            return AAPL_INFO

    stock_router.yf.Ticker = Slow
    before = stock_router._limiter.remaining()
    results = []

    def hit():
        started.wait()
        results.append(client.get("/stock/AAPL"))

    threads = [threading.Thread(target=hit) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert all(r.status_code == 200 for r in results)
    assert before - stock_router._limiter.remaining() == 2, "one .info for five concurrent requests"
    assert sorted(r.headers["X-Cache"] for r in results) == ["HIT"] * 4 + ["MISS"]


def test_clear_cache_forgets_everything(client, fake_yfinance, market):
    fake_yfinance.info_payload = AAPL_INFO
    client.get("/stock/AAPL")
    get(client, "WEEK", FRIDAY)

    assert stock_router.clear_cache() == {"l1": 3, "l2": 3}  # info + insights + window
    assert client.get("/stock/AAPL").headers["X-Cache"] == "MISS"
    assert get(client, "WEEK", FRIDAY).headers["X-Cache"] == "MISS"


# --- DELETE /cache and /status.state --------------------------------------
def test_delete_cache_empties_both_tiers_but_not_the_stored_state(client, fake_yfinance, market):
    fake_yfinance.info_for = dict(KNOWN)
    wid = _create(client, symbols=["AAPL"])["watchListId"]
    client.get(f"/watchlist/{wid}")
    get(client, "WEEK", FRIDAY)
    assert client.get("/status").json()["cache"]["l1"]["entries"] == 3  # info + insights + window

    resp = client.delete("/cache")

    assert resp.status_code == 200
    body = resp.json()
    assert body["cleared"] == {"l1": 3, "l2": 3}
    assert body["cache"]["l1"]["entries"] == 0 and body["cache"]["l2"]["entries"] == 0
    assert (body["cache"]["hits"], body["cache"]["misses"]) == (0, 0)
    assert client.get("/stock/AAPL").headers["X-Cache"] == "MISS", "everything is fetched live again"
    assert client.get(f"/watchlist/{wid}").status_code == 200, "the watchlist is stored state, not cache"
    assert client.get("/user/u1/watchlists").json()["count"] == 1


def test_delete_cache_requires_the_admin_token_when_one_is_configured(client, monkeypatch):
    import main

    monkeypatch.setattr(main, "ADMIN_TOKEN", "s3cret")
    assert client.delete("/cache").status_code == 401
    assert client.delete("/cache", headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert client.delete("/cache", headers={"X-Admin-Token": "s3cret"}).status_code == 200

    monkeypatch.setattr(main, "ADMIN_TOKEN", None)
    assert client.delete("/cache").status_code == 200, "no token configured: open (development default)"


def test_delete_cache_with_the_disk_tier_off_reports_l2_zero(client, market):
    get(client, "WEEK", FRIDAY)
    stock_router._cache.close()  # L2 gone
    assert client.delete("/cache").json()["cleared"] == {"l1": 1, "l2": 0}


def test_status_reports_where_the_stored_state_lives(client):
    _create(client, symbols=["AAPL"])
    state = client.get("/status").json()["state"]
    assert state == {"backend": "sqlite", "path": ":memory:", "schema_version": 1, "users": 2, "watchlists": 1,
                     "portfolios": 0, "portfolio_lots": 0}
