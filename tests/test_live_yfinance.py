"""
Opt-in smoke tests against the REAL Yahoo Finance API via yfinance.

They are skipped by default because they need network access and consume a
handful of requests from the free-tier budget. Run them locally with:

    LIVE_YF=1 pytest tests/test_live_yfinance.py -v

These are the tests that validate assumptions the mocked suite cannot:
the actual frame/info shape yfinance returns today, NaN handling on real data,
and that the endpoints produce strictly valid JSON end-to-end.
"""

import json
import os
from datetime import date, datetime, timedelta, timezone

import pytest

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("LIVE_YF") != "1", reason="set LIVE_YF=1 to run live Yahoo Finance tests"),
]


def _strict_json(text: str):
    def _reject(token):
        raise ValueError(f"invalid JSON token: {token}")

    return json.loads(text, parse_constant=_reject)


def test_live_snapshot_aapl(client):
    resp = client.get("/stock/AAPL")

    assert resp.status_code == 200, resp.text
    body = _strict_json(resp.text)
    assert set(body) == {"ticker", "sector", "fulldayPrice", "currency", "symbol",
                         "language", "longName", "exchange", "market", "displayName"}
    assert body["symbol"] == "AAPL" and body["currency"] == "USD"
    assert body["sector"] == "Technology"
    assert body["fulldayPrice"] > 0
    assert resp.headers["X-Cache"] == "MISS"  # the cache is cleared before each test
    assert client.get("/stock/AAPL").headers["X-Cache"] == "HIT"


def test_live_snapshot_etf_has_null_sector(client):
    body = _strict_json(client.get("/stock/VTI").text)
    assert body["sector"] is None
    assert body["fulldayPrice"] > 0


def test_live_snapshot_unknown_ticker_is_404(client):
    assert client.get("/stock/THISTICKERDOESNOTEXIST123").status_code in (404, 502)


PERIODS = ["DAY", "WEEK", "MONTH", "HALF_YEAR", "YEAR", "FIVE_YEAR"]
NOMINAL_SPAN = {"DAY": 1, "WEEK": 7, "MONTH": 30, "HALF_YEAR": 182, "YEAR": 365, "FIVE_YEAR": 5 * 365 + 2}


def _recent_weekday(days_back: int):
    d = datetime.now(timezone.utc).date() - timedelta(days=days_back)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _window(body):
    return date.fromisoformat(body["window"]["start"]), date.fromisoformat(body["window"]["end"])


def _ohlc_sane(record) -> bool:
    return 0 < record["low"] <= min(record["open"], record["close"]) <= max(record["open"], record["close"]) <= record["high"]


# --------------------------------------------------------------------------
# The window rule against real data, rolling
# --------------------------------------------------------------------------
@pytest.mark.parametrize("period", PERIODS)
def test_live_historic_rolling(client, period):
    resp = client.get(f"/stock/AAPL/historic?period={period}")

    assert resp.status_code == 200, resp.text
    body = _strict_json(resp.text)
    assert body["period"] == period and body["count"] >= 1
    start, end = _window(body)
    today = datetime.now(timezone.utc).date()
    assert today - timedelta(days=5) <= end <= today + timedelta(days=1)  # the last session
    assert end.weekday() < 5
    assert body["referenceDate"] in (today.isoformat(), (today - timedelta(days=1)).isoformat(), (today + timedelta(days=1)).isoformat())
    stamps = [p["datetime"] for p in body["data"]]
    assert stamps == sorted(stamps)
    assert all(start.isoformat() <= s[:10] <= end.isoformat() for s in stamps)
    assert stamps[-1][:10] == end.isoformat()
    assert all(set(p) == {"datetime", "open", "high", "low", "close"} for p in body["data"])
    assert all(_ohlc_sane(p) for p in body["data"])
    if period == "DAY":
        assert start == end and 1 <= body["count"] <= 8  # hourly bars of one session (partial while open)
    elif period == "WEEK":
        # 5 sessions: `start` is the FIRST session, so Mon..Fri spans 4
        # calendar days, Tue..Mon 6, and each holiday inside adds one
        # (the offline twin pins 4 / 6 / 7 exactly; live we allow a few).
        assert body["count"] == 5
        assert stamps[0] == start.isoformat() and stamps[-1] == end.isoformat()
        assert all(date.fromisoformat(s).weekday() < 5 for s in stamps)
        assert 4 <= (end - start).days <= 10
    else:
        assert (end - start).days == NOMINAL_SPAN[period] - 1
        assert all(len(s) == 10 for s in stamps)


def test_live_aggregated_records_contain_the_daily_extremes(client):
    """A YEAR's last fortnight record must carry the extremes of the daily
    bars it aggregates (served by a MONTH window over the same days).

    Both windows are anchored on the same *past* weekday so neither contains
    the running session: a rolling YEAR and an anchored MONTH are two live
    calls, and during market hours Yahoo's bar for today changes between
    them (high/close tick by tick), which made the rolling version of this
    test fail whenever it ran while the market was open. The bin is taken
    from the documented rule - the 14 calendar days ending on D' - not
    inferred from the previous record's stamp; bars with a null high/low
    are ignored; prices are compared to the cent since the two windows come
    from two different upstream range queries."""
    reference = _recent_weekday(3).isoformat()  # a completed session (D' resolves holidays)
    year = _strict_json(client.get(f"/stock/AAPL/historic?period=YEAR&referenceDate={reference}").text)
    year_window = year["results"][reference]
    end = year_window["window"]["end"]
    assert end <= reference
    month = _strict_json(client.get(f"/stock/AAPL/historic?period=MONTH&referenceDate={end}").text)["results"][end]
    assert month["window"]["end"] == end

    bin_start = (date.fromisoformat(end) - timedelta(days=13)).isoformat()
    daily_in_last_bin = [p for p in month["data"] if bin_start <= p["datetime"] <= end]
    assert daily_in_last_bin and daily_in_last_bin[-1]["datetime"] == end
    highs = [p["high"] for p in daily_in_last_bin if p["high"] is not None]
    lows = [p["low"] for p in daily_in_last_bin if p["low"] is not None]

    last = year_window["data"][-1]
    assert last["datetime"] == end
    cent = lambda expected: pytest.approx(expected, abs=0.01)  # noqa: E731
    assert last["high"] == cent(max(highs))
    assert last["low"] == cent(min(lows))
    assert last["close"] == cent(daily_in_last_bin[-1]["close"])
    assert last["open"] == cent(daily_in_last_bin[0]["open"])


def test_live_each_window_is_one_upstream_call(client):
    import stock_router

    before = stock_router._limiter.remaining()
    for period in PERIODS:
        assert client.get(f"/stock/MSFT/historic?period={period}").status_code == 200
    assert before - stock_router._limiter.remaining() == 6  # 1 per window, each a different key
    for period in PERIODS:
        assert client.get(f"/stock/MSFT/historic?period={period}").headers["X-Cache"] == "HIT"
    assert before - stock_router._limiter.remaining() == 6  # the repeats cost nothing


def test_live_unknown_ticker_historic_is_404_not_500(client):
    assert client.get("/stock/THISTICKERDOESNOTEXIST123/historic").status_code in (404, 502)


def test_live_highlow_endpoint_is_gone(client):
    assert client.get("/stock/AAPL/highlow").status_code == 404


# --------------------------------------------------------------------------
# referenceDate
# --------------------------------------------------------------------------
def test_live_week_ending_on_a_past_weekday(client):
    import stock_router

    before = stock_router._limiter.remaining()
    reference = _recent_weekday(45)

    resp = client.get(f"/stock/AAPL/historic?period=WEEK&referenceDate={reference.isoformat()}")

    assert resp.status_code == 200, resp.text
    h = _strict_json(resp.text)["results"][reference.isoformat()]
    assert h["window"]["end"] == reference.isoformat()  # a weekday (barring a holiday) is its own D'
    assert h["count"] == 5 and h["data"][-1]["datetime"] == reference.isoformat()
    assert all(_ohlc_sane(p) for p in h["data"])
    assert before - stock_router._limiter.remaining() == 1


def test_live_sunday_resolves_to_friday(client):
    weekday = _recent_weekday(20)
    sunday = weekday - timedelta(days=weekday.weekday() + 1)
    friday = sunday - timedelta(days=2)

    resp = client.get(f"/stock/AAPL/historic?period=DAY&referenceDate={sunday.isoformat()}")

    assert resp.status_code == 200, resp.text
    result = _strict_json(resp.text)["results"][sunday.isoformat()]
    assert result["window"] == {"start": friday.isoformat(), "end": friday.isoformat()}
    assert 6 <= result["count"] <= 8  # a regular NYSE session at hourly bars
    assert all(p["datetime"].startswith(friday.isoformat()) for p in result["data"])
    assert datetime.fromisoformat(result["data"][0]["datetime"]).strftime("%H:%M") == "09:30"  # open-anchored bars


def test_live_multiple_reference_dates(client):
    import stock_router

    before = stock_router._limiter.remaining()
    dates = [_recent_weekday(n) for n in (45, 100, 200)]

    resp = client.get("/stock/AAPL/historic?period=WEEK&referenceDate=" + ",".join(d.isoformat() for d in dates))

    assert resp.status_code == 200, resp.text
    body = _strict_json(resp.text)
    assert list(body["results"]) == [d.isoformat() for d in dates]
    for d in dates:
        assert body["results"][d.isoformat()]["count"] == 5
    assert before - stock_router._limiter.remaining() == 3  # one live call per date


def test_live_beyond_retention_is_422_without_a_call(client):
    import stock_router

    before = stock_router._limiter.remaining()
    resp = client.get("/stock/AAPL/historic?period=DAY&referenceDate=2019-01-02")
    assert resp.status_code == 422 and "hourly" in resp.json()["detail"]
    assert stock_router._limiter.remaining() == before


def test_live_month_ending_years_ago(client):
    body = _strict_json(client.get("/stock/AAPL/historic?period=MONTH&referenceDate=2015-03-31").text)

    h = body["results"]["2015-03-31"]
    assert h["window"] == {"start": "2015-03-02", "end": "2015-03-31"}
    assert 19 <= h["count"] <= 23 and h["data"][-1]["datetime"] == "2015-03-31"
    assert all(_ohlc_sane(p) for p in h["data"])


def test_live_date_before_listing_is_null(client):
    resp = client.get("/stock/AAPL/historic?period=MONTH&referenceDate=1970-01-01,2015-03-31")
    assert resp.status_code == 200, resp.text
    body = _strict_json(resp.text)
    assert body["results"]["1970-01-01"] is None
    assert body["results"]["2015-03-31"]["count"] > 0


@pytest.mark.parametrize("symbol", ["SAP.DE", "0700.HK", "BARC.L"])
def test_live_exchange_suffix_dotted_symbols(client, symbol):
    """Dots as exchange suffixes are Yahoo-native and must work directly."""
    resp = client.get(f"/stock/{symbol}/historic?period=WEEK")

    assert resp.status_code == 200, resp.text
    body = _strict_json(resp.text)
    assert body["ticker"] == symbol
    assert body["count"] >= 1


def test_live_us_share_class_dot_is_resolved_via_dash_fallback(client):
    """Yahoo only knows BRK-B; BRK.B must still answer via the dash retry."""
    resp = client.get("/stock/BRK.B/historic?period=WEEK")

    assert resp.status_code == 200, resp.text
    assert _strict_json(resp.text)["count"] >= 1
    assert _strict_json(resp.text)["symbol"] == "BRK-B"


def test_live_snapshot_dotted_share_class(client):
    resp = client.get("/stock/BRK.B")

    assert resp.status_code == 200, resp.text
    body = _strict_json(resp.text)
    assert body["ticker"] == "BRK.B"
    assert body["symbol"] == "BRK-B"  # Yahoo's canonical form
    assert body["fulldayPrice"] > 0


# --- /stock/{symbol}/insights ----------------------------------------------
INSIGHTS_GROUPS = {
    "recommendation": {"recommendationKey", "recommendationMean", "numberOfAnalystOpinions"},
    "priceTarget": {"targetHighPrice", "targetLowPrice", "targetMeanPrice", "targetMedianPrice"},
    "financialHealth": {"totalCash", "totalDebt", "revenueGrowth", "profitMargins"},
}


def test_live_insights_aapl_share_the_snapshot_fetch(client):
    """Real `.info` carries the financialData keys, with the types the
    offline fake assumes; the insights read the snapshot's cache entry."""
    assert client.get("/stock/AAPL").status_code == 200
    resp = client.get("/stock/AAPL/insights")

    assert resp.status_code == 200, resp.text
    assert resp.headers["X-Cache"] == "HIT", "served from the entry the snapshot just fetched"
    body = _strict_json(resp.text)
    assert set(body) == {"ticker", "symbol", "asOf", "currency", "financialCurrency", *INSIGHTS_GROUPS}
    fetched = datetime.strptime(body["asOf"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert abs((datetime.now(timezone.utc) - fetched).total_seconds()) < 120, "asOf = the fetch just made"
    assert int(resp.headers["Age"]) < 120
    for group, keys in INSIGHTS_GROUPS.items():
        assert set(body[group]) == keys, group
    assert (body["currency"], body["financialCurrency"]) == ("USD", "USD")
    rec = body["recommendation"]
    assert rec["recommendationKey"] in {"strong_buy", "buy", "hold", "underperform", "sell"}
    assert 1 <= rec["recommendationMean"] <= 5 and rec["numberOfAnalystOpinions"] > 0
    targets = body["priceTarget"]
    assert 0 < targets["targetLowPrice"] <= targets["targetMeanPrice"] <= targets["targetHighPrice"]
    assert isinstance(body["financialHealth"]["totalCash"], int) and body["financialHealth"]["totalCash"] > 0


def test_live_insights_etf_is_200_with_nulls(client):
    resp = client.get("/stock/VTI/insights")

    assert resp.status_code == 200, resp.text
    body = _strict_json(resp.text)
    assert body["recommendation"]["recommendationKey"] is None  # absent or Yahoo's "none"
    assert all(v is None for v in body["priceTarget"].values())
    assert body["financialHealth"]["totalCash"] is None


def test_live_insights_foreign_issuer_reports_in_its_own_currency(client):
    """TSM trades in USD but reports in TWD: why both currencies are served."""
    body = _strict_json(client.get("/stock/TSM/insights").text)

    assert body["currency"] == "USD"
    assert body["financialCurrency"] == "TWD"


def test_live_insights_unknown_ticker_is_404(client):
    assert client.get("/stock/THISTICKERDOESNOTEXIST123/insights").status_code in (404, 502)


def test_live_symbol_status_lists_both_info_entries(client):
    assert client.get("/stock/MSFT/insights").status_code == 200

    view = client.get("/status/MSFT").json()

    assert view["info"]["state"] == view["insights"]["state"] == "fresh"
    assert (view["info"]["ttlSeconds"], view["insights"]["ttlSeconds"]) == (300, 86400)


def test_live_sector_list_matches_yahoo(client):
    """Every key served by /sector is a sector Yahoo knows, under the same
    display name (11 requests, one `yf.Sector` per key)."""
    import yfinance as yf

    sectors = client.get("/sector").json()["sectors"]

    for sector in sectors:
        # yfinance logs and swallows fetch errors by default: a bad key or
        # a failed request shows up as name None, not as an exception.
        assert yf.Sector(sector["key"]).name == sector["name"], sector


def test_live_sector_top_performers(client):
    """The screener's real answer: field names, units, ranking, filters
    (1 request). Checks what the offline suite assumes about Yahoo."""
    resp = client.get("/sector/technology/top-performers", params={"limit": 20})

    assert resp.status_code == 200, resp.text
    assert resp.headers["X-Cache"] == "MISS"
    body = _strict_json(resp.text)
    performers = body["performers"]
    assert 10 <= body["count"] == len(performers) <= 20  # Technology has far more than 10 qualifying stocks
    assert [p["rank"] for p in performers] == list(range(1, len(performers) + 1))
    changes = [p["changePercent"] for p in performers]
    assert all(isinstance(c, (int, float)) for c in changes), performers  # the field name is right
    assert changes == sorted(changes, reverse=True)
    assert (body["period"], body["market"], body["rankedBy"]) == ("today", "mid-large", "changePercent")
    for p in performers:
        assert p["symbol"] and p["name"] and p["currency"] == "USD", p
        # the default band is mid + large caps (>= $2B); rows contradicting it are dropped, so exact
        assert p["marketCap"] >= 2_000_000_000 and p["price"] >= 5, p
        # changePercent is in percent (8.7 = +8.7 %), not a fraction
        assert abs(p["change"] / p["previousClose"] * 100 - p["changePercent"]) < 0.05, p
        assert p["marketTime"].endswith("Z")

    again = client.get("/sector/Technology/top-performers")
    assert again.headers["X-Cache"] == "HIT"
    assert again.json()["performers"] == performers[:10]


def test_live_seeded_snapshot_matches_an_info_fetched_one(client):
    """The assumption behind seeding /stock/{symbol} from the screener: its
    quotes carry what `.info` gives the snapshot (3 requests: the screener,
    then `.info`)."""
    top = client.get("/sector/technology/top-performers", params={"limit": 1}).json()["performers"][0]
    symbol = top["symbol"]
    info = client.get(f"/status/{symbol}").json()["info"]
    assert info is not None and info["source"] == "sector-screener", (
        "not seeded: the screener's quote lacks one of the fields a snapshot needs", top)

    seeded_resp = client.get(f"/stock/{symbol}")
    assert seeded_resp.headers["X-Cache"] == "HIT"
    seeded = seeded_resp.json()
    assert (seeded["fulldayPrice"], seeded["longName"]) == (top["price"], top["name"])

    assert client.delete("/cache").status_code == 200
    fetched_resp = client.get(f"/stock/{symbol}")
    assert fetched_resp.headers["X-Cache"] == "MISS"
    fetched = fetched_resp.json()
    for field in ("ticker", "symbol", "sector", "currency", "language", "longName", "exchange", "market", "displayName"):
        assert seeded[field] == fetched[field], (field, seeded[field], fetched[field])
    # seconds apart: the price may have ticked, not more
    assert abs(seeded["fulldayPrice"] - fetched["fulldayPrice"]) <= 0.02 * fetched["fulldayPrice"]


@pytest.mark.parametrize("market, low, high", [("small", 300_000_000, 2_000_000_000),
                                               ("mid", 2_000_000_000, 10_000_000_000),
                                               ("large", 10_000_000_000, None)])
def test_live_top_performers_by_market_cap(client, market, low, high):
    """Every served row's own `marketCap` is inside its band, exactly: Yahoo
    filters on `intradaymarketcap`, which can disagree with the quote (a
    "small cap" quoted at $8.8B was seen), and such rows are dropped
    (1 request each)."""
    resp = client.get("/sector/technology/top-performers", params={"market": market, "limit": 20})

    assert resp.status_code == 200, resp.text
    performers = _strict_json(resp.text)["performers"]
    assert performers, "no qualifying stock"
    for p in performers:
        assert isinstance(p["marketCap"], (int, float)), ("no marketCap in the quote", p)
        assert p["marketCap"] >= low, p
        assert high is None or p["marketCap"] < high, p


def test_live_last_year_field_units_and_ranking(client):
    """What the offline suite assumes about `period=last-year`: the screener
    accepts `fiftytwowkpercentchange` as a sort field, the quotes carry the
    figure as `fiftyTwoWeekChangePercent`, in PERCENT (checked against one
    year of closes), and every row has it (2 requests: screener + history)."""
    import yfinance as yf

    resp = client.get("/sector/technology/top-performers", params={"period": "last-year", "limit": 20})

    assert resp.status_code == 200, resp.text
    body = _strict_json(resp.text)
    assert body["rankedBy"] == "fiftyTwoWeekChangePercent"
    performers = body["performers"]
    changes = [p["fiftyTwoWeekChangePercent"] for p in performers]
    assert len(changes) >= 10 and all(isinstance(c, (int, float)) for c in changes), performers  # field name
    assert changes == sorted(changes, reverse=True)

    top = performers[0]
    closes = yf.Ticker(top["symbol"]).history(start=datetime.now(timezone.utc).date() - timedelta(days=365), auto_adjust=False)["Close"]
    computed = (top["price"] / float(closes.iloc[0]) - 1) * 100
    # percent, not a fraction (which would be ~100x smaller); Yahoo's base day may differ by a session or two
    assert top["fiftyTwoWeekChangePercent"] == pytest.approx(computed, rel=0.25, abs=5), (top, computed)


def test_live_screener_really_sorts_by_the_52_week_change(client):
    """Yahoo sorts server-side (the local re-sort only orders the rows it
    sent): the top 20 descending all beat the bottom 20 ascending. If the
    sort field were ignored, both would be ticker-ordered (2 requests)."""
    import yfinance as yf

    import stock_router

    query = stock_router._top_performers_query("Technology", stock_router.MarketCap.LARGE)

    def values(ascending):
        quotes = yf.screen(query, sortField="fiftytwowkpercentchange", sortAsc=ascending, size=20)["quotes"]
        return [q["fiftyTwoWeekChangePercent"] for q in quotes if q.get("fiftyTwoWeekChangePercent") is not None]

    best, worst = values(False), values(True)
    assert best and worst
    assert min(best) > max(worst), (best, worst)
