"""GET /status/{symbol}: what the cache holds for one symbol. Read-only -
no upstream call, and the cache is left exactly as it was (no LRU
recency, no promotion, no counters) - and limited to that symbol's keys."""

from datetime import timedelta

import pytest

import stock_router
from tests.test_insights_endpoint import AAPL_FULL_INFO, CLOCK_START_ISO
from tests.test_window_rule import FRIDAY, get

SNAPSHOT_TTL = stock_router.SNAPSHOT_TTL_SECONDS
INSIGHTS_TTL = stock_router.INSIGHTS_TTL_SECONDS
NEGATIVE_TTL = stock_router.NEGATIVE_TTL_SECONDS
STALE_MAX_AGE = stock_router.STALE_MAX_AGE_SECONDS

EMPTY = {"info": None, "insights": None, "alias": None, "charts": []}


def status(client, symbol: str) -> dict:
    resp = client.get(f"/status/{symbol}")
    assert resp.status_code == 200, resp.text
    assert "X-Cache" not in resp.headers, "the view is not a cached upstream result"
    return resp.json()


def sections(view: dict) -> dict:
    return {k: view[k] for k in EMPTY}


def test_view_after_a_snapshot_and_a_window(client, fake_yfinance, market, cache_clock):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    client.get("/stock/AAPL")
    get(client, "WEEK", FRIDAY)
    cache_clock.advance(30)

    view = status(client, "AAPL")

    assert view["symbol"] == "AAPL" and view["cacheEnabled"] is True
    assert view["info"] == {
        "unknownSymbol": False,
        "source": "info",
        "state": "fresh",
        "storedAt": CLOCK_START_ISO,
        "expiresAt": "1970-01-12T13:51:40Z",
        "ageSeconds": 30,
        "ttlSeconds": 300,
        "tiers": ["l1", "l2"],
    }
    assert view["insights"]["ttlSeconds"] == 86400 and view["insights"]["state"] == "fresh"
    assert view["alias"] is None
    [chart] = view["charts"]
    # WEEK ending FRIDAY: 7 nominal days + the 14-day look-back, [first, day after)
    assert (chart["interval"], chart["firstDay"], chart["dayAfter"]) == (
        "1d",
        (FRIDAY - timedelta(days=20)).isoformat(),
        (FRIDAY + timedelta(days=1)).isoformat(),
    )
    assert chart["bars"] > 0 and chart["state"] == "fresh"
    assert chart["ttlSeconds"] == stock_router.CLOSED_WINDOW_TTL_SECONDS, "a window ended in the past"


def test_nothing_cached_is_200_with_empty_sections(client):
    view = status(client, "MSFT")

    assert view == {"symbol": "MSFT", "cacheEnabled": True, **EMPTY}


def test_symbol_is_upper_cased(client, fake_yfinance):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    client.get("/stock/AAPL")

    assert status(client, "aapl")["symbol"] == "AAPL"
    assert status(client, "aapl")["info"] is not None


def test_states_follow_the_clock_per_entry(client, fake_yfinance, cache_clock):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    client.get("/stock/AAPL")

    cache_clock.advance(SNAPSHOT_TTL + 1)
    view = status(client, "AAPL")
    assert (view["info"]["state"], view["insights"]["state"]) == ("stale", "fresh")

    cache_clock.advance(STALE_MAX_AGE)  # info beyond its stale allowance: not listed
    view = status(client, "AAPL")
    assert view["info"] is None and view["insights"]["state"] == "fresh"

    cache_clock.advance(INSIGHTS_TTL - (SNAPSHOT_TTL + 1 + STALE_MAX_AGE))  # exactly 24 h after the fetch
    assert status(client, "AAPL")["insights"]["state"] == "stale"

    cache_clock.advance(STALE_MAX_AGE + 1)
    assert status(client, "AAPL")["insights"] is None


def test_an_unknown_symbol_is_shown_as_remembered(client, fake_yfinance):
    client.get("/stock/NOPE")

    view = status(client, "NOPE")

    for kind in ("info", "insights"):
        assert view[kind]["unknownSymbol"] is True and view[kind]["ttlSeconds"] == NEGATIVE_TTL


def test_a_learned_alias_is_shown_and_the_dashed_form_is_its_own_namespace(client, fake_yfinance):
    fake_yfinance.info_for = {"BRK-B": dict(AAPL_FULL_INFO, symbol="BRK-B")}
    client.get("/stock/BRK.B")

    dotted = status(client, "BRK.B")
    assert dotted["alias"]["yahooSymbol"] == "BRK-B"
    assert dotted["info"] is not None
    assert sections(status(client, "BRK-B")) == EMPTY, "keys follow the symbol as requested"


@pytest.mark.parametrize("other", ["AAPLX", "AAP", "AA:PL", "aapl.b"])
def test_only_this_symbols_entries_are_listed(client, fake_yfinance, other):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    client.get(f"/stock/{other}")
    client.get(f"/stock/{other}/insights")

    assert status(client, "AAPL") == {"symbol": "AAPL", "cacheEnabled": True, **EMPTY}
    if ":" not in other:
        assert status(client, other)["info"] is not None


@pytest.mark.parametrize("colliding", ["AA:PL", "AA:INFO", "AA:INSIGHTS", "AA:ALIAS", "AA:CHART:1D:X:Y"])
def test_prefix_collision_via_a_colon_symbol_is_not_listed(client, fake_yfinance, colliding):
    """"AA:INFO" caches "AA:INFO:info"; for "AA" that reads as kind
    "INFO" with a rest - neither the lower-case kind nor a bare one."""
    fake_yfinance.info_payload = AAPL_FULL_INFO
    client.get(f"/stock/{colliding}")
    client.get(f"/stock/{colliding}/insights")

    assert f"{colliding}:info" in stock_router._cache.memory._store
    assert status(client, "AA") == {"symbol": "AA", "cacheEnabled": True, **EMPTY}, "nothing listed, nothing added"
    assert status(client, colliding)["info"] is not None, "the colliding symbol still sees its own"


def test_after_a_restart_entries_show_as_l2_only_and_viewing_does_not_promote(client, fake_yfinance):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    client.get("/stock/AAPL")
    stock_router._cache.memory.clear()  # what a restart does to L1

    view = status(client, "AAPL")
    assert view["info"]["tiers"] == ["l2"] and view["insights"]["tiers"] == ["l2"]
    assert stock_router.cache_stats()["promotions"] == 0 and stock_router.cache_stats()["l1"]["entries"] == 0

    client.get("/stock/AAPL")  # a real read promotes
    assert status(client, "AAPL")["info"]["tiers"] == ["l1", "l2"]


def test_viewing_makes_no_upstream_call_and_changes_nothing(client, fake_yfinance, market):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    client.get("/stock/AAPL")
    get(client, "WEEK", FRIDAY)
    client.get("/stock/MSFT")  # newer than AAPL's: touching AAPL's would reorder L1
    cache = stock_router._cache
    budget = stock_router._limiter.remaining()
    chart_calls = len(fake_yfinance.calls)
    counters = {k: stock_router.cache_stats()[k] for k in ("hits", "misses", "stale", "promotions")}
    l1_order = list(cache.memory._store)
    l2_rows = cache.disk._conn.execute("SELECT key, access_seq FROM cache ORDER BY key").fetchall()

    for _ in range(3):
        status(client, "AAPL")

    assert stock_router._limiter.remaining() == budget and len(fake_yfinance.calls) == chart_calls
    assert {k: stock_router.cache_stats()[k] for k in counters} == counters
    assert list(cache.memory._store) == l1_order, "L1 recency untouched"
    assert cache.disk._conn.execute("SELECT key, access_seq FROM cache ORDER BY key").fetchall() == l2_rows


def test_with_the_cache_disabled_the_view_says_so(client, fake_yfinance, monkeypatch):
    monkeypatch.setattr(stock_router, "CACHE_ENABLED", False)
    fake_yfinance.info_payload = AAPL_FULL_INFO
    client.get("/stock/AAPL")

    assert status(client, "AAPL") == {"symbol": "AAPL", "cacheEnabled": False, **EMPTY}


def test_global_status_is_unchanged(client):
    body = client.get("/status").json()

    assert set(body) == {"status", "message", "upstream_budget", "cache", "state"}
