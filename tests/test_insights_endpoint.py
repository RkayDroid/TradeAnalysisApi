"""Tests for GET /stock/{symbol}/insights (analyst consensus, price
targets, financial health) and the two cache entries one `.info` fetch
writes: `{SYMBOL}:info` (snapshot fields, SNAPSHOT_TTL) and
`{SYMBOL}:insights` (insights fields, INSIGHTS_TTL). Whichever endpoint
misses makes the fetch, and the fetch refreshes both. Budget accounting
(`_limiter.remaining()`) is the oracle for upstream calls."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from yfinance.exceptions import YFRateLimitError

import stock_router
from tests.test_snapshot_endpoint import AAPL_INFO, EXPECTED_KEYS as SNAPSHOT_KEYS
from tests.test_watchlist import KNOWN, VTI_INFO, _create
from tests.test_window_rule import FRIDAY, get

SNAPSHOT_TTL = stock_router.SNAPSHOT_TTL_SECONDS
INSIGHTS_TTL = stock_router.INSIGHTS_TTL_SECONDS
NEGATIVE_TTL = stock_router.NEGATIVE_TTL_SECONDS
STALE_MAX_AGE = stock_router.STALE_MAX_AGE_SECONDS

# FakeClock's start (tests/conftest.py), as the insights' `asOf`.
CLOCK_START_ISO = "1970-01-12T13:46:40Z"

# AAPL_INFO plus the `financialData` keys `.info` carries for a covered stock.
AAPL_FULL_INFO = dict(
    AAPL_INFO,
    financialCurrency="USD",
    recommendationKey="buy",
    recommendationMean=1.9,
    numberOfAnalystOpinions=38,
    targetHighPrice=300.0,
    targetLowPrice=200.0,
    targetMeanPrice=255.5,
    targetMedianPrice=250.0,
    totalCash=61550000256,
    totalDebt=105234000128,
    revenueGrowth=0.061,
    profitMargins=0.263,
)

# The body without `asOf` (which depends on the clock; see `figures`).
AAPL_INSIGHTS = {
    "ticker": "AAPL",
    "symbol": "AAPL",
    "currency": "USD",
    "financialCurrency": "USD",
    "recommendation": {"recommendationKey": "buy", "recommendationMean": 1.9, "numberOfAnalystOpinions": 38},
    "priceTarget": {
        "targetHighPrice": 300.0,
        "targetLowPrice": 200.0,
        "targetMeanPrice": 255.5,
        "targetMedianPrice": 250.0,
    },
    "financialHealth": {
        "totalCash": 61550000256,
        "totalDebt": 105234000128,
        "revenueGrowth": 0.061,
        "profitMargins": 0.263,
    },
}

NULL_RECOMMENDATION = {"recommendationKey": None, "recommendationMean": None, "numberOfAnalystOpinions": None}
NULL_PRICE_TARGET = {"targetHighPrice": None, "targetLowPrice": None, "targetMeanPrice": None, "targetMedianPrice": None}
NULL_FINANCIAL_HEALTH = {"totalCash": None, "totalDebt": None, "revenueGrowth": None, "profitMargins": None}


def spent(before: int) -> int:
    return before - stock_router._limiter.remaining()


def figures(body: dict) -> dict:
    """The body minus `asOf`."""
    return {k: v for k, v in body.items() if k != "asOf"}


def _strict_json(text: str):
    def _reject(token):
        raise ValueError(f"invalid JSON token: {token}")

    return json.loads(text, parse_constant=_reject)


# ==========================================================================
# Shape and values
# ==========================================================================
def test_insights_have_exact_shape_and_values(client, fake_yfinance, cache_clock):
    fake_yfinance.info_payload = AAPL_FULL_INFO

    resp = client.get("/stock/aapl/insights")

    assert resp.status_code == 200
    assert _strict_json(resp.text) == {**AAPL_INSIGHTS, "asOf": CLOCK_START_ISO}
    assert list(resp.json())[:3] == ["ticker", "symbol", "asOf"]
    assert resp.headers["X-Cache"] == "MISS"
    assert resp.headers["Age"] == "0"


def test_large_integers_stay_integers(client, fake_yfinance):
    fake_yfinance.info_payload = AAPL_FULL_INFO

    health = client.get("/stock/AAPL/insights").json()["financialHealth"]

    assert isinstance(health["totalCash"], int) and isinstance(health["totalDebt"], int)


def test_snapshot_is_unchanged_and_insights_do_not_leak_into_it(client, fake_yfinance):
    fake_yfinance.info_payload = AAPL_FULL_INFO

    resp = client.get("/stock/AAPL")

    assert set(resp.json()) == SNAPSHOT_KEYS, "no insights fields, no asOf / fetchedAt"
    assert "Age" not in resp.headers


def test_etf_is_200_with_every_insights_field_null(client, fake_yfinance):
    fake_yfinance.info_payload = VTI_INFO  # no financialData module at all

    resp = client.get("/stock/VTI/insights")

    assert resp.status_code == 200
    assert figures(resp.json()) == {
        "ticker": "VTI",
        "symbol": "VTI",
        "currency": "USD",
        "financialCurrency": None,
        "recommendation": NULL_RECOMMENDATION,
        "priceTarget": NULL_PRICE_TARGET,
        "financialHealth": NULL_FINANCIAL_HEALTH,
    }


def test_uncovered_stock_has_null_recommendation_but_keeps_its_financials(client, fake_yfinance):
    info = dict(AAPL_FULL_INFO, recommendationKey="none")
    for key in ("recommendationMean", "numberOfAnalystOpinions", *NULL_PRICE_TARGET):
        del info[key]
    fake_yfinance.info_payload = info

    body = client.get("/stock/AAPL/insights").json()

    assert body["recommendation"] == NULL_RECOMMENDATION, "Yahoo's 'none' is served as null"
    assert body["priceTarget"] == NULL_PRICE_TARGET
    assert body["financialHealth"] == AAPL_INSIGHTS["financialHealth"], "nulls are per field, not per group"


@pytest.mark.parametrize("raw", ["none", "None", "NONE", " none "])
def test_recommendation_key_none_in_any_case_is_null(client, fake_yfinance, raw):
    fake_yfinance.info_payload = dict(AAPL_FULL_INFO, recommendationKey=raw)

    assert client.get("/stock/AAPL/insights").json()["recommendation"]["recommendationKey"] is None


def test_other_recommendation_keys_pass_through(client, fake_yfinance):
    fake_yfinance.info_payload = dict(AAPL_FULL_INFO, recommendationKey="strong_buy")

    assert client.get("/stock/AAPL/insights").json()["recommendation"]["recommendationKey"] == "strong_buy"


def test_nan_values_are_served_as_null_and_the_body_is_strict_json(client, fake_yfinance):
    fake_yfinance.info_payload = dict(
        AAPL_FULL_INFO, revenueGrowth=float("nan"), targetMeanPrice=float("nan"), recommendationMean=float("nan")
    )

    resp = client.get("/stock/AAPL/insights")

    body = _strict_json(resp.text)  # NaN would be an invalid JSON token
    assert body["financialHealth"]["revenueGrowth"] is None
    assert body["priceTarget"]["targetMeanPrice"] is None
    assert body["recommendation"]["recommendationMean"] is None
    assert body["financialHealth"]["profitMargins"] == 0.263


def test_financial_currency_can_differ_from_the_trading_currency(client, fake_yfinance):
    fake_yfinance.info_payload = dict(AAPL_FULL_INFO, symbol="TSM", financialCurrency="TWD")

    body = client.get("/stock/TSM/insights").json()

    assert (body["currency"], body["financialCurrency"]) == ("USD", "TWD")


# ==========================================================================
# Errors and symbols
# ==========================================================================
def test_unknown_symbol_is_404(client, fake_yfinance):
    fake_yfinance.info_payload = {"trailingPegRatio": None}

    resp = client.get("/stock/nope123/insights")

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Ticker NOPE123 not found."
    assert "X-Cache" not in resp.headers and "Age" not in resp.headers, "error responses carry neither"


def test_429_when_the_budget_is_exhausted_and_nothing_is_cached(client, fake_yfinance, monkeypatch):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    monkeypatch.setattr(stock_router._limiter, "max_calls", 1)  # .info needs 2

    assert client.get("/stock/AAPL/insights").status_code == 429


@pytest.mark.parametrize(
    "failure, status", [(YFRateLimitError(), 429), (RuntimeError("connection reset"), 502)]
)
def test_yahoo_failures_map_to_429_or_502_never_500(client, fake_yfinance, failure, status):
    class Failing(fake_yfinance):
        @property
        def info(self):
            raise failure

    stock_router.yf.Ticker = Failing

    assert client.get("/stock/AAPL/insights").status_code == status


def test_dotted_share_class_is_retried_in_dash_form(client, fake_yfinance):
    fake_yfinance.info_for = {"BRK-B": dict(AAPL_FULL_INFO, symbol="BRK-B")}
    before = stock_router._limiter.remaining()

    body = client.get("/stock/brk.b/insights").json()

    assert (body["ticker"], body["symbol"]) == ("BRK.B", "BRK-B")
    assert spent(before) == 4, "the dotted attempt and the dashed retry, 2 calls each"
    assert client.get("/stock/BRK.B").json()["symbol"] == "BRK-B"
    assert spent(before) == 4, "the snapshot entry was written by the same fetch"


# ==========================================================================
# One .info fetch, two entries
# ==========================================================================
@pytest.mark.parametrize(
    "first, second", [("/stock/AAPL", "/stock/AAPL/insights"), ("/stock/AAPL/insights", "/stock/AAPL")]
)
def test_snapshot_and_insights_share_one_fetch_in_either_order(client, fake_yfinance, first, second):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    before = stock_router._limiter.remaining()

    assert client.get(first).headers["X-Cache"] == "MISS"
    assert client.get(second).headers["X-Cache"] == "HIT"
    assert spent(before) == 2
    assert set(stock_router._cache.memory._store) == {"AAPL:info", "AAPL:insights"}


def test_a_watchlist_view_warms_the_insights(client, fake_yfinance):
    fake_yfinance.info_for = {**KNOWN, "AAPL": AAPL_FULL_INFO}
    wid = _create(client, symbols=["AAPL", "MSFT"])["watchListId"]
    client.get(f"/watchlist/{wid}")
    before = stock_router._limiter.remaining()

    resp = client.get("/stock/AAPL/insights")

    assert resp.headers["X-Cache"] == "HIT" and spent(before) == 0
    assert figures(resp.json()) == AAPL_INSIGHTS


def test_insights_outlive_the_snapshot_entry(client, fake_yfinance, cache_clock):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    before = stock_router._limiter.remaining()
    client.get("/stock/AAPL/insights")

    cache_clock.advance(SNAPSHOT_TTL + 60)  # the snapshot fields expired, the insights did not

    assert client.get("/stock/AAPL/insights").headers["X-Cache"] == "HIT"
    assert spent(before) == 2
    assert client.get("/stock/AAPL").headers["X-Cache"] == "MISS", "the price still refreshes every 5 minutes"
    assert spent(before) == 4


def test_insights_are_refetched_after_their_ttl(client, fake_yfinance, cache_clock):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    before = stock_router._limiter.remaining()
    client.get("/stock/AAPL/insights")

    cache_clock.advance(INSIGHTS_TTL - 1)
    assert client.get("/stock/AAPL/insights").headers["X-Cache"] == "HIT"

    cache_clock.advance(1)
    fake_yfinance.info_payload = dict(AAPL_FULL_INFO, recommendationKey="hold")
    resp = client.get("/stock/AAPL/insights")
    assert resp.headers["X-Cache"] == "MISS" and spent(before) == 4
    assert resp.json()["recommendation"]["recommendationKey"] == "hold"


def test_the_insights_ttl_setting_is_honoured(client, fake_yfinance, cache_clock, monkeypatch):
    monkeypatch.setattr(stock_router, "INSIGHTS_TTL_SECONDS", 60)
    fake_yfinance.info_payload = AAPL_FULL_INFO
    client.get("/stock/AAPL/insights")

    cache_clock.advance(60)

    assert client.get("/stock/AAPL/insights").headers["X-Cache"] == "MISS"


def test_the_insights_ttl_is_read_from_mwl_insights_ttl_seconds(tmp_path):
    """The setting is read at import, so check it in a fresh interpreter."""
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "MWL_INSIGHTS_TTL_SECONDS": "3600", "MWL_CACHE_DIR": str(tmp_path)}
    out = subprocess.run(
        [sys.executable, "-c", "import stock_router; print(stock_router.INSIGHTS_TTL_SECONDS)"],
        cwd=root, env=env, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == "3600.0"
    assert INSIGHTS_TTL == 24 * 3600, "default: a day"


def test_every_info_fetch_refreshes_the_insights(client, fake_yfinance, cache_clock):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    client.get("/stock/AAPL/insights")
    cache_clock.advance(SNAPSHOT_TTL + 1)
    fake_yfinance.info_payload = dict(AAPL_FULL_INFO, recommendationKey="hold")

    assert client.get("/stock/AAPL").headers["X-Cache"] == "MISS"  # the snapshot refresh...
    resp = client.get("/stock/AAPL/insights")

    assert resp.headers["X-Cache"] == "HIT"  # ...rewrote the insights: no call of their own
    assert resp.json()["recommendation"]["recommendationKey"] == "hold"
    assert resp.headers["Age"] == "0", "as fresh as the snapshot refresh"


def test_a_missing_insights_entry_is_refetched_and_refreshes_the_snapshot_entry(client, fake_yfinance, cache_clock):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    before = stock_router._limiter.remaining()
    client.get("/stock/AAPL")
    cache_clock.advance(100)
    stock_router._cache.delete("AAPL:insights")  # e.g. evicted

    assert client.get("/stock/AAPL/insights").headers["X-Cache"] == "MISS"
    assert spent(before) == 4
    assert stock_router._cache.lookup("AAPL:info").stored_at == cache_clock(), "rewritten by the same fetch"


def test_unknown_symbol_is_negatively_cached_in_both_entries(client, fake_yfinance, cache_clock):
    before = stock_router._limiter.remaining()

    assert client.get("/stock/NOPE/insights").status_code == 404
    assert client.get("/stock/NOPE").status_code == 404
    assert spent(before) == 2, "the second 404 costs nothing"
    for kind in ("info", "insights"):
        entry = stock_router._cache.lookup(f"NOPE:{kind}")
        assert entry.value is None and entry.expires_at - entry.stored_at == NEGATIVE_TTL, "never a day"

    cache_clock.advance(NEGATIVE_TTL)
    fake_yfinance.info_for = {"NOPE": dict(AAPL_FULL_INFO, symbol="NOPE")}  # listed in the meantime
    resp = client.get("/stock/NOPE/insights")
    assert resp.status_code == 200 and resp.headers["X-Cache"] == "MISS"


def test_stale_insights_are_served_when_the_budget_is_gone(client, fake_yfinance, cache_clock, monkeypatch):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    live = client.get("/stock/AAPL/insights").json()
    cache_clock.advance(INSIGHTS_TTL + 1)
    monkeypatch.setattr(stock_router._limiter, "max_calls", 0)

    resp = client.get("/stock/AAPL/insights")

    assert resp.status_code == 200 and resp.headers["X-Cache"] == "STALE"
    assert resp.json() == live, "same body, including the original asOf"
    assert resp.headers["Age"] == str(int(INSIGHTS_TTL) + 1), "whole seconds since the fetch"


def test_stale_allowance_still_applies(client, fake_yfinance, cache_clock, monkeypatch):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    client.get("/stock/AAPL/insights")
    cache_clock.advance(INSIGHTS_TTL + STALE_MAX_AGE + 1)
    monkeypatch.setattr(stock_router._limiter, "max_calls", 0)

    assert client.get("/stock/AAPL/insights").status_code == 429


def test_stale_snapshot_while_the_insights_are_still_fresh(client, fake_yfinance, cache_clock, monkeypatch):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    snapshot = client.get("/stock/AAPL").json()
    cache_clock.advance(SNAPSHOT_TTL + 1)
    monkeypatch.setattr(stock_router._limiter, "max_calls", 0)

    resp = client.get("/stock/AAPL")
    assert resp.headers["X-Cache"] == "STALE" and resp.json() == snapshot
    assert client.get("/stock/AAPL/insights").headers["X-Cache"] == "HIT"


def test_concurrent_snapshot_and_insights_misses_make_one_fetch(client, fake_yfinance):
    class Slow(fake_yfinance):
        @property
        def info(self):
            time.sleep(0.05)  # long enough for every thread to be in the miss path
            return AAPL_FULL_INFO

    stock_router.yf.Ticker = Slow
    before = stock_router._limiter.remaining()
    started = threading.Barrier(6)
    results = []

    def hit(path):
        started.wait()
        results.append(client.get(path))

    threads = [threading.Thread(target=hit, args=(p,)) for p in ["/stock/AAPL", "/stock/AAPL/insights"] * 3]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert all(r.status_code == 200 for r in results)
    assert spent(before) == 2, "one .info for six concurrent requests across both endpoints"
    assert sorted(r.headers["X-Cache"] for r in results) == ["HIT"] * 5 + ["MISS"]


def test_cache_disabled_says_bypass(client, fake_yfinance, monkeypatch):
    monkeypatch.setattr(stock_router, "CACHE_ENABLED", False)
    fake_yfinance.info_payload = AAPL_FULL_INFO
    before = stock_router._limiter.remaining()

    assert client.get("/stock/AAPL").headers["X-Cache"] == "BYPASS"
    resp = client.get("/stock/AAPL/insights")
    assert resp.headers["X-Cache"] == "BYPASS" and resp.headers["Age"] == "0"
    assert figures(resp.json()) == AAPL_INSIGHTS
    assert spent(before) == 4, "every call is live"
    assert stock_router.cache_stats()["l1"]["entries"] == 0


def test_each_entry_keeps_only_the_fields_its_builder_reads(client, fake_yfinance):
    fake_yfinance.info_payload = AAPL_FULL_INFO  # carries noise: companyOfficers, marketCap...

    client.get("/stock/AAPL")

    info = stock_router._cache.get_fresh("AAPL:info").value
    insights = stock_router._cache.get_fresh("AAPL:insights").value
    assert set(info) == {*stock_router._SNAPSHOT_INFO_FIELDS, "fetchedAt"}
    assert set(insights) == {*stock_router._INSIGHTS_INFO_FIELDS, "fetchedAt"}
    assert not {"companyOfficers", "marketCap", "recommendationKey"} & set(info)


# ==========================================================================
# Data age: asOf + Age
# ==========================================================================
def test_as_of_is_the_fetch_time_and_age_grows_on_hits(client, fake_yfinance, cache_clock):
    fake_yfinance.info_payload = AAPL_FULL_INFO
    first = client.get("/stock/AAPL/insights")
    cache_clock.advance(120)

    again = client.get("/stock/AAPL/insights")

    assert again.headers["X-Cache"] == "HIT"
    assert again.json() == first.json(), "a HIT serves the same body, asOf included"
    assert again.json()["asOf"] == CLOCK_START_ISO
    assert (first.headers["Age"], again.headers["Age"]) == ("0", "120")


def test_x_cache_and_age_are_readable_by_the_browser_frontend(client, fake_yfinance):
    fake_yfinance.info_payload = AAPL_FULL_INFO

    resp = client.get("/stock/AAPL/insights", headers={"Origin": "http://localhost:5173"})

    exposed = {h.strip().lower() for h in resp.headers["access-control-expose-headers"].split(",")}
    assert {"x-cache", "age"} <= exposed


# ==========================================================================
# Keys: everything for a symbol under "{SYMBOL}:"
# ==========================================================================
def test_every_key_starts_with_the_symbol(client, fake_yfinance, market):
    fake_yfinance.info_for = {"AAPL": AAPL_FULL_INFO, "BRK-B": dict(AAPL_FULL_INFO, symbol="BRK-B")}
    client.get("/stock/AAPL")
    get(client, "WEEK", FRIDAY)  # AAPL chart window
    client.get("/stock/BRK.B/insights")  # learns the alias

    keys = set(stock_router._cache.memory._store)

    assert {k for k in keys if k.startswith("AAPL:")} == {
        "AAPL:info",
        "AAPL:insights",
        *(k for k in keys if k.startswith("AAPL:chart:1d:")),
    }
    assert len([k for k in keys if k.startswith("AAPL:chart:1d:")]) == 1
    assert {k for k in keys if k.startswith("BRK.B:")} == {"BRK.B:info", "BRK.B:insights", "BRK.B:alias"}
    assert keys <= {k for k in keys if k.startswith(("AAPL:", "BRK.B:"))}, "no key outside a symbol prefix"
