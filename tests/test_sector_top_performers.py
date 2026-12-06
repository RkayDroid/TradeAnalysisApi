"""GET /sector/{sector}/top-performers - a sector's best stocks today,
from one (fake) screener call per sector, refreshed on the clock hour."""

from datetime import datetime, timezone

import pytest
from yfinance.exceptions import YFRateLimitError

import stock_router

URL = "/sector/{}/top-performers"
MARKET_TIME = 1_763_305_198  # 2025-11-16T14:59:58Z


def at(hh: int, mm: int = 0, ss: int = 0) -> float:
    return datetime(2026, 11, 16, hh, mm, ss, tzinfo=timezone.utc).timestamp()


def quote(symbol: str, pct, **extra) -> dict:
    """A screener quote shaped like Yahoo's (formatted=false)."""
    return {
        "symbol": symbol,
        "longName": f"{symbol} Inc.",
        "shortName": symbol,
        "regularMarketPrice": 100.0,
        "regularMarketChange": pct,
        "regularMarketChangePercent": pct,
        "regularMarketPreviousClose": 95.0,
        "fiftyTwoWeekChangePercent": 20.0,
        "marketCap": 5_000_000_000,
        "regularMarketVolume": 1_000_000,
        "currency": "USD",
        "exchange": "NMS",
        "marketState": "REGULAR",
        "regularMarketTime": MARKET_TIME,
        "quoteType": "EQUITY",  # not served
        "language": "en-US",  # not served; read when seeding the snapshot
        "market": "us_market",  # idem
        **extra,
    }


def quotes(n: int) -> list:
    """n quotes deliberately NOT in ranking order: S00 +0.0 %, S01 +1.0 % ..."""
    return [quote(f"S{i:02d}", float(i)) for i in range(n)]


@pytest.fixture
def clock(cache_clock):
    cache_clock.now = at(13, 20)
    return cache_clock


# --------------------------------------------------------------------------
# The response
# --------------------------------------------------------------------------
def test_ranked_by_session_change_best_first_default_ten(client, screener, clock):
    screener.response = {"quotes": quotes(20)}

    resp = client.get(URL.format("technology"))

    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 10
    assert [p["symbol"] for p in body["performers"]] == [f"S{i:02d}" for i in range(19, 9, -1)]
    assert [p["rank"] for p in body["performers"]] == list(range(1, 11))


def test_body_and_record_shape(client, screener, clock):
    screener.response = {"quotes": [quote("NVDA", 4.25, regularMarketPrice=180.5, regularMarketChange=7.35,
                                          regularMarketPreviousClose=173.15, fiftyTwoWeekChangePercent=38.6,
                                          marketCap=4_400_000_000_000, regularMarketVolume=98_765_432)]}

    body = client.get(URL.format("technology")).json()

    assert body == {
        "sector": {"key": "technology", "name": "Technology"},
        "period": "today",
        "market": "mid-large",
        "rankedBy": "changePercent",
        "region": "us",
        "filters": {"minMarketCap": 2_000_000_000, "maxMarketCap": None, "minPrice": 5},
        "asOf": "2026-11-16T13:20:00Z",
        "nextRefreshAt": "2026-11-16T14:00:00Z",
        "count": 1,
        "performers": [{
            "rank": 1, "symbol": "NVDA", "name": "NVDA Inc.", "price": 180.5, "change": 7.35,
            "changePercent": 4.25, "previousClose": 173.15, "fiftyTwoWeekChangePercent": 38.6,
            "marketCap": 4_400_000_000_000,
            "volume": 98_765_432, "currency": "USD", "exchange": "NMS", "marketState": "REGULAR",
            "marketTime": "2025-11-16T14:59:58Z",
        }],
    }


@pytest.mark.parametrize("limit", [1, 5, 20])
def test_limit(client, screener, clock, limit):
    screener.response = {"quotes": quotes(25)}

    body = client.get(URL.format("technology"), params={"limit": limit}).json()

    assert body["count"] == limit
    assert body["performers"][0]["symbol"] == "S24"


def test_at_most_twenty_rows_are_kept_even_if_yahoo_sends_more(client, screener, clock):
    screener.response = {"quotes": quotes(25)}  # Yahoo may honour its default count (25)

    client.get(URL.format("technology"))
    entry = stock_router.fetch_top_performers("technology", "Technology")

    assert len(entry.performers) == 20
    assert entry.performers[-1]["symbol"] == "S05"


@pytest.mark.parametrize("limit", ["0", "21", "-1", "ten", "2.5"])
def test_limit_outside_1_to_20_is_422_before_any_call(client, screener, clock, limit):
    resp = client.get(URL.format("technology"), params={"limit": limit})

    assert resp.status_code == 422
    assert screener.calls == []


def test_fewer_qualifying_stocks_than_the_limit(client, screener, clock):
    screener.response = {"quotes": quotes(3)}

    body = client.get(URL.format("utilities"), params={"limit": 20}).json()

    assert body["count"] == 3


def test_no_qualifying_stock_is_an_empty_list(client, screener, clock):
    screener.response = {"quotes": []}

    resp = client.get(URL.format("utilities"))

    assert resp.status_code == 200
    assert resp.json()["count"] == 0 and resp.json()["performers"] == []


def test_on_a_down_day_the_best_are_negative_and_still_ranked(client, screener, clock):
    screener.response = {"quotes": [quote("A", -3.0), quote("B", -0.5), quote("C", -1.25)]}

    body = client.get(URL.format("energy")).json()

    assert [(p["symbol"], p["changePercent"]) for p in body["performers"]] == [("B", -0.5), ("C", -1.25), ("A", -3.0)]


def test_missing_or_nan_change_ranks_last_and_is_null(client, screener, clock):
    screener.response = {"quotes": [quote("NAN", float("nan")), quote("NONE", None), quote("UP", 1.0),
                                    {"symbol": "BARE"}]}

    body = client.get(URL.format("energy")).json()

    assert [p["symbol"] for p in body["performers"]][0] == "UP"
    tail = {p["symbol"]: p for p in body["performers"][1:]}
    assert set(tail) == {"NAN", "NONE", "BARE"}
    assert all(p["changePercent"] is None for p in tail.values())
    assert tail["BARE"] == {
        "rank": tail["BARE"]["rank"], "symbol": "BARE", "name": None, "price": None, "change": None,
        "changePercent": None, "previousClose": None, "fiftyTwoWeekChangePercent": None,
        "marketCap": None, "volume": None,
        "currency": None, "exchange": None, "marketState": None, "marketTime": None,
    }


def test_name_falls_back_to_short_name_and_nan_values_are_null(client, screener, clock):
    screener.response = {"quotes": [quote("X", 2.0, longName=None, shortName="Xco", marketCap=float("nan"))]}

    performer = client.get(URL.format("energy")).json()["performers"][0]

    assert performer["name"] == "Xco"
    assert performer["marketCap"] is None


def test_quotes_without_a_symbol_are_skipped(client, screener, clock):
    screener.response = {"quotes": [quote("OK", 1.0), {"regularMarketChangePercent": 50.0}, quote("", 9.0), "junk"]}

    body = client.get(URL.format("energy")).json()

    assert [p["symbol"] for p in body["performers"]] == ["OK"]


# --------------------------------------------------------------------------
# Which sector, and what is asked of Yahoo
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "given, key, name",
    [
        ("technology", "technology", "Technology"),
        ("Technology", "technology", "Technology"),
        ("TECHNOLOGY", "technology", "Technology"),
        ("financial-services", "financial-services", "Financial Services"),
        ("Financial Services", "financial-services", "Financial Services"),
        ("financial services", "financial-services", "Financial Services"),
    ],
)
def test_sector_by_key_or_name_case_insensitive(client, screener, clock, given, key, name):
    body = client.get(URL.format(given)).json()

    assert body["sector"] == {"key": key, "name": name}
    sector_filter = screener.calls[0]["query"]["operands"][0]
    assert sector_filter == {"operator": "EQ", "operands": ["sector", name]}


@pytest.mark.parametrize("given", ["crypto", "Information Technology", "tech", "consumer_cyclical"])
def test_unknown_sector_is_404_before_any_call(client, screener, clock, given):
    before = stock_router._limiter.remaining()

    resp = client.get(URL.format(given))

    assert resp.status_code == 404
    assert "GET /sector" in resp.json()["detail"]
    assert screener.calls == []
    assert stock_router._limiter.remaining() == before


# The request the endpoint made before `period` / `market` existed (v3.10.0),
# except that it now asks for TOP_PERFORMERS_FETCH_SIZE rows instead of 20,
# to replace rows whose own values contradict the filters.
PRE_PARAMETER_REQUEST = {
    "query": {"operator": "AND", "operands": [
        {"operator": "EQ", "operands": ["sector", "Healthcare"]},
        {"operator": "EQ", "operands": ["region", "us"]},
        {"operator": "GTE", "operands": ["intradaymarketcap", 2_000_000_000]},
        {"operator": "GTE", "operands": ["intradayprice", 5]},
    ]},
    "sortField": "percentchange",
    "sortAsc": False,
    "size": 50,
}


def test_without_period_or_market_the_screener_call_is_the_previous_one(client, screener, clock):
    client.get(URL.format("healthcare"))

    assert screener.calls == [PRE_PARAMETER_REQUEST]


def test_the_explicit_defaults_are_the_same_request_and_the_same_cache_entry(client, screener, clock):
    implicit = client.get(URL.format("healthcare"))
    explicit = client.get(URL.format("healthcare"), params={"period": "today", "market": "mid-large"})

    assert screener.calls == [PRE_PARAMETER_REQUEST]
    assert (implicit.headers["X-Cache"], explicit.headers["X-Cache"]) == ("MISS", "HIT")
    assert implicit.json() == explicit.json()


def test_without_parameters_every_previous_field_keeps_its_value(client, screener, clock):
    """A client written before `period` / `market` reads the same values:
    the response only gains fields."""
    screener.response = {"quotes": [quote("NVDA", 4.25)]}

    body = client.get(URL.format("technology")).json()

    previous_top = {"sector", "region", "filters", "asOf", "nextRefreshAt", "count", "performers"}
    assert previous_top <= set(body)
    assert body["region"] == "us"
    assert {k: body["filters"][k] for k in ("minMarketCap", "minPrice")} == {"minMarketCap": 2_000_000_000, "minPrice": 5}
    previous_row = {"rank", "symbol", "name", "price", "change", "changePercent", "previousClose", "marketCap",
                    "volume", "currency", "exchange", "marketState", "marketTime"}
    assert previous_row <= set(body["performers"][0])
    assert set(body) - previous_top == {"period", "market", "rankedBy"}
    assert set(body["performers"][0]) - previous_row == {"fiftyTwoWeekChangePercent"}


def test_the_screener_call(client, screener, clock):
    client.get(URL.format("healthcare"), params={"market": "large"})

    assert screener.calls == [{
        "query": {"operator": "AND", "operands": [
            {"operator": "EQ", "operands": ["sector", "Healthcare"]},
            {"operator": "EQ", "operands": ["region", "us"]},
            {"operator": "GTE", "operands": ["intradaymarketcap", 10_000_000_000]},
            {"operator": "GTE", "operands": ["intradayprice", 5]},
        ]},
        "sortField": "percentchange",
        "sortAsc": False,
        "size": 50,
    }]


def test_one_fetch_costs_one_upstream_call(client, screener, clock):
    before = stock_router._limiter.remaining()

    client.get(URL.format("healthcare"))

    assert stock_router._limiter.remaining() == before - 1


# --------------------------------------------------------------------------
# period (today / last-year) and market (small / mid / large)
# --------------------------------------------------------------------------
CAP_FILTERS = {
    "small": [{"operator": "GTE", "operands": ["intradaymarketcap", 300_000_000]},
              {"operator": "LT", "operands": ["intradaymarketcap", 2_000_000_000]}],
    "mid": [{"operator": "GTE", "operands": ["intradaymarketcap", 2_000_000_000]},
            {"operator": "LT", "operands": ["intradaymarketcap", 10_000_000_000]}],
    "large": [{"operator": "GTE", "operands": ["intradaymarketcap", 10_000_000_000]}],
    "mid-large": [{"operator": "GTE", "operands": ["intradaymarketcap", 2_000_000_000]}],
}
FILTERS = {
    "small": {"minMarketCap": 300_000_000, "maxMarketCap": 2_000_000_000, "minPrice": 5},
    "mid": {"minMarketCap": 2_000_000_000, "maxMarketCap": 10_000_000_000, "minPrice": 5},
    "large": {"minMarketCap": 10_000_000_000, "maxMarketCap": None, "minPrice": 5},
    "mid-large": {"minMarketCap": 2_000_000_000, "maxMarketCap": None, "minPrice": 5},
}
MARKETS = ["small", "mid", "large", "mid-large"]
SORT_FIELDS = {"today": "percentchange", "last-year": "fiftytwowkpercentchange"}
RANKED_BY = {"today": "changePercent", "last-year": "fiftyTwoWeekChangePercent"}


@pytest.mark.parametrize("market", MARKETS)
@pytest.mark.parametrize("period", ["today", "last-year"])
def test_period_and_market_are_passed_to_the_screener(client, screener, clock, period, market):
    body = client.get(URL.format("industrials"), params={"period": period, "market": market}).json()

    assert screener.calls == [{
        "query": {"operator": "AND", "operands": [
            {"operator": "EQ", "operands": ["sector", "Industrials"]},
            {"operator": "EQ", "operands": ["region", "us"]},
            *CAP_FILTERS[market],
            {"operator": "GTE", "operands": ["intradayprice", 5]},
        ]},
        "sortField": SORT_FIELDS[period],
        "sortAsc": False,
        "size": 50,
    }]
    assert (body["period"], body["market"], body["rankedBy"]) == (period, market, RANKED_BY[period])
    assert body["filters"] == FILTERS[market]


def test_the_size_bands_do_not_overlap_and_mid_large_spans_mid_and_large():
    caps, market = stock_router.TOP_PERFORMERS_MARKET_CAPS, stock_router.MarketCap
    bands = [caps[m] for m in (market.SMALL, market.MID, market.LARGE)]

    assert [band.maximum for band in bands[:-1]] == [band.minimum for band in bands[1:]]
    assert bands[-1].maximum is None
    assert caps[market.MID_LARGE] == (caps[market.MID].minimum, caps[market.LARGE].maximum)
    assert set(caps) == set(market)  # every accepted value has a band


def test_last_year_is_ranked_by_the_52_week_change(client, screener, clock):
    # today's change and the 52-week change deliberately disagree
    screener.response = {"quotes": [
        quote("DAYSTAR", 9.0, fiftyTwoWeekChangePercent=-10.0),
        quote("STEADY", 0.5, fiftyTwoWeekChangePercent=85.0),
        quote("MIDDLE", 2.0, fiftyTwoWeekChangePercent=30.0),
    ]}

    body = client.get(URL.format("technology"), params={"period": "last-year"}).json()

    assert [(p["rank"], p["symbol"], p["fiftyTwoWeekChangePercent"]) for p in body["performers"]] == [
        (1, "STEADY", 85.0), (2, "MIDDLE", 30.0), (3, "DAYSTAR", -10.0)]
    assert [p["changePercent"] for p in body["performers"]] == [0.5, 2.0, 9.0]  # today's change still served


def test_today_is_still_ranked_by_the_session_change(client, screener, clock):
    screener.response = {"quotes": [
        quote("DAYSTAR", 9.0, fiftyTwoWeekChangePercent=-10.0),
        quote("STEADY", 0.5, fiftyTwoWeekChangePercent=85.0),
    ]}

    body = client.get(URL.format("technology"), params={"period": "today"}).json()

    assert [p["symbol"] for p in body["performers"]] == ["DAYSTAR", "STEADY"]


def test_last_year_missing_or_nan_52_week_change_ranks_last_and_is_null(client, screener, clock):
    screener.response = {"quotes": [
        quote("NAN", 5.0, fiftyTwoWeekChangePercent=float("nan")),
        quote("NONE", 5.0, fiftyTwoWeekChangePercent=None),
        quote("UP", 1.0, fiftyTwoWeekChangePercent=12.5),
    ]}

    body = client.get(URL.format("technology"), params={"period": "last-year"}).json()

    assert [p["symbol"] for p in body["performers"]][0] == "UP"
    assert {p["symbol"]: p["fiftyTwoWeekChangePercent"] for p in body["performers"][1:]} == {"NAN": None, "NONE": None}


@pytest.mark.parametrize(
    "params, period, market",
    [
        ({}, "today", "mid-large"),
        ({"period": "LAST-YEAR"}, "last-year", "mid-large"),
        ({"market": "Mid-Large"}, "today", "mid-large"),
        ({"market": "LARGE"}, "today", "large"),
        ({"period": "Last-Year", "market": "MID"}, "last-year", "mid"),
        ({"period": " today ", "market": " Small "}, "today", "small"),
    ],
)
def test_period_and_market_defaults_and_case_insensitivity(client, screener, clock, params, period, market):
    body = client.get(URL.format("energy"), params=params).json()

    assert (body["period"], body["market"]) == (period, market)
    assert screener.calls[0]["sortField"] == SORT_FIELDS[period]


@pytest.mark.parametrize(
    "params",
    [{"period": "week"}, {"period": "month"}, {"period": "last_year"}, {"period": ""},
     {"market": "micro"}, {"market": "mega"}, {"market": "medium"}, {"market": "mid_large"},
     {"market": "all"}, {"market": ""}],
)
def test_unknown_period_or_market_is_422_before_any_call(client, screener, clock, params):
    before = stock_router._limiter.remaining()

    resp = client.get(URL.format("technology"), params=params)

    assert resp.status_code == 422
    assert screener.calls == []
    assert stock_router._limiter.remaining() == before


def test_each_period_and_market_is_fetched_and_cached_separately(client, screener, clock):
    combos = [(p, m) for p in ("today", "last-year") for m in MARKETS]

    first = [client.get(URL.format("technology"), params={"period": p, "market": m}) for p, m in combos]
    again = [client.get(URL.format("technology"), params={"period": p, "market": m, "limit": 3}) for p, m in combos]

    assert [r.headers["X-Cache"] for r in first] == ["MISS"] * 8
    assert [r.headers["X-Cache"] for r in again] == ["HIT"] * 8
    assert len(screener.calls) == 8
    assert len({repr(call) for call in screener.calls}) == 8  # eight different requests


def test_a_cached_period_and_market_is_served_its_own_rows(client, screener, clock):
    for market, symbol, cap in (("mid", "MIDCO", 5e9), ("large", "BIGCO", 50e9), ("mid-large", "EITHERCO", 20e9)):
        screener.response = {"quotes": [quote(symbol, 1.0, marketCap=cap)]}
        client.get(URL.format("technology"), params={"market": market})

    served = {market: client.get(URL.format("technology"), params={"market": market})
              for market in ("mid", "large", "mid-large")}

    assert {m: r.headers["X-Cache"] for m, r in served.items()} == {"mid": "HIT", "large": "HIT", "mid-large": "HIT"}
    assert {m: r.json()["performers"][0]["symbol"] for m, r in served.items()} == {
        "mid": "MIDCO", "large": "BIGCO", "mid-large": "EITHERCO"}  # mid-large is not a merge of the other two
    assert client.get(URL.format("technology")).json()["performers"][0]["symbol"] == "EITHERCO"  # the default


def test_a_last_year_fetch_seeds_the_snapshot_too(client, screener, clock):
    screener.response = {"quotes": [quote("AAA", 1.0, regularMarketPrice=42.0, marketCap=900_000_000)]}
    client.get(URL.format("technology"), params={"period": "last-year", "market": "small"})

    resp = client.get("/stock/AAA")

    assert (resp.headers["X-Cache"], resp.json()["fulldayPrice"], resp.json()["sector"]) == ("HIT", 42.0, "Technology")


def test_openapi_lists_the_allowed_values(client):
    params = {p["name"]: p for p in
              client.get("/openapi.json").json()["paths"]["/sector/{sector}/top-performers"]["get"]["parameters"]}
    schemas = client.get("/openapi.json").json()["components"]["schemas"]

    def enum_of(name):
        schema = params[name]["schema"]
        ref = schema.get("$ref") or schema.get("allOf", [{}])[0].get("$ref")
        return (schemas[ref.rsplit("/", 1)[1]] if ref else schema)["enum"], schema.get("default")

    assert enum_of("period") == (["today", "last-year"], "today")
    assert enum_of("market") == (["small", "mid", "large", "mid-large"], "mid-large")


# --------------------------------------------------------------------------
# Rows whose own values contradict the filters are dropped
#
# Yahoo's screener filters on its own figures (`intradaymarketcap`,
# `intradayprice`), which can disagree with the quote: live, a "small cap"
# came back with a quoted marketCap of $8.8B.
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "market, outside, inside",
    [
        ("small", [8_848_545_792, 2_000_000_000, 299_999_999], [300_000_000, 1_999_999_999]),
        ("mid", [1_999_999_999, 10_000_000_000, 4e12], [2_000_000_000, 9_999_999_999]),
        ("large", [9_999_999_999, 5e8], [10_000_000_000, 4e12]),
        ("mid-large", [1_999_999_999, 3e8], [2_000_000_000, 4e12]),
    ],
)
def test_rows_whose_market_cap_is_outside_the_band_are_dropped(client, screener, clock, market, outside, inside):
    screener.response = {"quotes": [quote(f"OUT{i}", 50.0 - i, marketCap=cap) for i, cap in enumerate(outside)]
                                   + [quote(f"IN{i}", 10.0 - i, marketCap=cap) for i, cap in enumerate(inside)]}

    body = client.get(URL.format("technology"), params={"market": market}).json()

    assert [p["symbol"] for p in body["performers"]] == [f"IN{i}" for i in range(len(inside))]
    assert [p["rank"] for p in body["performers"]] == list(range(1, len(inside) + 1))
    low, high = body["filters"]["minMarketCap"], body["filters"]["maxMarketCap"]
    assert all(low <= p["marketCap"] and (high is None or p["marketCap"] < high) for p in body["performers"])


def test_rows_priced_below_the_floor_are_dropped(client, screener, clock):
    screener.response = {"quotes": [quote("CHEAP", 9.0, regularMarketPrice=4.99), quote("FIVE", 1.0, regularMarketPrice=5.0)]}

    body = client.get(URL.format("technology")).json()

    assert [p["symbol"] for p in body["performers"]] == ["FIVE"]


def test_a_missing_market_cap_or_price_is_not_a_contradiction(client, screener, clock):
    screener.response = {"quotes": [quote("NOCAP", 3.0, marketCap=None), quote("NANCAP", 2.0, marketCap=float("nan")),
                                    quote("NOPRICE", 1.0, regularMarketPrice=None, marketCap=1e9)]}

    body = client.get(URL.format("technology"), params={"market": "small"}).json()

    assert [p["symbol"] for p in body["performers"]] == ["NOCAP", "NANCAP", "NOPRICE"]


def test_dropped_rows_are_replaced_by_the_next_best_up_to_twenty(client, screener, clock):
    # the 5 best movers are really $8.8B companies; 30 genuine small caps follow
    screener.response = {"quotes": [quote(f"BIG{i}", 90.0 - i, marketCap=8.8e9) for i in range(5)]
                                   + [quote(f"S{i:02d}", 50.0 - i, marketCap=1e9) for i in range(30)]}

    body = client.get(URL.format("technology"), params={"market": "small", "limit": 20}).json()

    assert body["count"] == 20
    assert [p["symbol"] for p in body["performers"]] == [f"S{i:02d}" for i in range(20)]


def test_dropped_rows_are_not_seeded(client, screener, clock):
    screener.response = {"quotes": [quote("BIGCO", 9.0, marketCap=8.8e9), quote("SMALLCO", 1.0, marketCap=1e9)]}

    client.get(URL.format("technology"), params={"market": "small"})

    assert client.get("/status/BIGCO").json()["info"] is None
    assert client.get("/status/SMALLCO").json()["info"]["source"] == "sector-screener"


# --------------------------------------------------------------------------
# Hourly refresh, on demand, on the clock
# --------------------------------------------------------------------------
def test_one_call_per_sector_per_hour_whatever_the_limit(client, screener, clock):
    screener.response = {"quotes": quotes(25)}

    first = client.get(URL.format("technology"), params={"limit": 5})
    clock.advance(600)
    second = client.get(URL.format("Technology"), params={"limit": 20})
    third = client.get(URL.format("technology"))

    assert len(screener.calls) == 1
    assert [r.headers["X-Cache"] for r in (first, second, third)] == ["MISS", "HIT", "HIT"]
    assert [r.json()["count"] for r in (first, second, third)] == [5, 20, 10]
    assert second.json()["performers"][:5] == first.json()["performers"]


def test_refreshed_on_the_first_request_after_the_clock_hour(client, screener, clock):
    screener.response = {"quotes": [quote("OLD", 1.0)]}
    first = client.get(URL.format("technology"))
    assert (first.headers["X-Cache"], first.headers["Age"]) == ("MISS", "0")

    clock.now = at(13, 59, 59)
    screener.response = {"quotes": [quote("NEW", 2.0)]}
    last_second = client.get(URL.format("technology"))
    assert last_second.headers["X-Cache"] == "HIT"
    assert last_second.headers["Age"] == str(39 * 60 + 59)
    assert last_second.json()["performers"][0]["symbol"] == "OLD"

    clock.now = at(14, 0, 0)
    on_the_hour = client.get(URL.format("technology"))
    assert on_the_hour.headers["X-Cache"] == "MISS"
    body = on_the_hour.json()
    assert body["performers"][0]["symbol"] == "NEW"
    assert (body["asOf"], body["nextRefreshAt"]) == ("2026-11-16T14:00:00Z", "2026-11-16T15:00:00Z")
    assert len(screener.calls) == 2


def test_fetched_just_before_the_hour_is_still_refreshed_at_the_hour(client, screener, clock):
    clock.now = at(13, 59, 30)
    assert client.get(URL.format("energy")).json()["nextRefreshAt"] == "2026-11-16T14:00:00Z"

    clock.now = at(14, 0, 0)

    assert client.get(URL.format("energy")).headers["X-Cache"] == "MISS"


def test_sectors_are_fetched_and_cached_separately(client, screener, clock):
    client.get(URL.format("technology"))
    client.get(URL.format("energy"))
    client.get(URL.format("technology"))
    client.get(URL.format("Energy"))

    sectors_asked = [call["query"]["operands"][0]["operands"][1] for call in screener.calls]
    assert sectors_asked == ["Technology", "Energy"]


def test_the_refresh_interval_is_configurable(client, screener, clock, monkeypatch):
    monkeypatch.setattr(stock_router, "TOP_PERFORMERS_REFRESH_SECONDS", 900)

    body = client.get(URL.format("energy")).json()

    assert body["nextRefreshAt"] == "2026-11-16T13:30:00Z"


def test_repeated_requests_do_not_alter_the_cached_rows(client, screener, clock):
    screener.response = {"quotes": quotes(20)}
    client.get(URL.format("energy"), params={"limit": 3}).json()["performers"].clear()

    body = client.get(URL.format("energy"), params={"limit": 20}).json()

    assert body["count"] == 20 and [p["rank"] for p in body["performers"]] == list(range(1, 21))


# --------------------------------------------------------------------------
# Failures: 429 / 502, or the previous hour served stale
# --------------------------------------------------------------------------
def test_yahoo_failure_without_cached_data_is_502(client, screener, clock):
    screener.raise_exc = RuntimeError("boom")

    resp = client.get(URL.format("technology"))

    assert resp.status_code == 502
    assert "X-Cache" not in resp.headers


def test_yahoo_rate_limit_is_429(client, screener, clock):
    screener.raise_exc = YFRateLimitError()

    assert client.get(URL.format("technology")).status_code == 429


def test_exhausted_budget_is_429_without_calling_yahoo(client, screener, clock, monkeypatch):
    monkeypatch.setattr(stock_router._limiter, "max_calls", 0)

    resp = client.get(URL.format("technology"))

    assert resp.status_code == 429
    assert screener.calls == []


@pytest.mark.parametrize("malformed", [{}, {"quotes": None}, {"quotes": "x"}, None])
def test_malformed_screener_answer_is_502_and_not_cached(client, screener, clock, malformed):
    screener.response = malformed

    assert client.get(URL.format("technology")).status_code == 502

    screener.response = {"quotes": [quote("OK", 1.0)]}
    resp = client.get(URL.format("technology"))
    assert (resp.status_code, resp.headers["X-Cache"]) == (200, "MISS")


@pytest.mark.parametrize("failure", ["yahoo_down", "budget_exhausted"])
def test_previous_hour_is_served_stale_when_the_refresh_fails(client, screener, clock, monkeypatch, failure):
    screener.response = {"quotes": [quote("OLD", 1.0)]}
    client.get(URL.format("technology"))

    clock.now = at(14, 5)
    if failure == "yahoo_down":
        screener.raise_exc = RuntimeError("down")
    else:
        monkeypatch.setattr(stock_router._limiter, "max_calls", 0)
    resp = client.get(URL.format("technology"))

    assert resp.status_code == 200
    assert resp.headers["X-Cache"] == "STALE"
    assert resp.headers["Age"] == str(45 * 60)
    body = resp.json()
    assert body["performers"][0]["symbol"] == "OLD"
    assert (body["asOf"], body["nextRefreshAt"]) == ("2026-11-16T13:20:00Z", "2026-11-16T14:00:00Z")


def test_not_served_stale_beyond_the_stale_allowance(client, screener, clock):
    client.get(URL.format("technology"))

    clock.now = at(15, 0, 1)  # expired 14:00 + STALE_MAX_AGE_SECONDS (1 h)
    screener.raise_exc = RuntimeError("down")

    assert client.get(URL.format("technology")).status_code == 502


# --------------------------------------------------------------------------
# The rest of the cache
# --------------------------------------------------------------------------
def test_cache_disabled_calls_every_time(client, screener, clock, monkeypatch):
    monkeypatch.setattr(stock_router, "CACHE_ENABLED", False)

    first = client.get(URL.format("technology"))
    second = client.get(URL.format("technology"))

    assert [r.headers["X-Cache"] for r in (first, second)] == ["BYPASS", "BYPASS"]
    assert len(screener.calls) == 2


def test_sector_entries_never_show_up_in_a_symbol_view(client, screener, clock):
    client.get(URL.format("technology"))

    for symbol in ("SECTOR", "sector", "TECHNOLOGY"):
        view = client.get(f"/status/{symbol}").json()
        assert (view["info"], view["insights"], view["alias"], view["charts"]) == (None, None, None, [])


def test_delete_cache_drops_the_sector_entries(client, screener, clock):
    client.get(URL.format("technology"))
    assert client.get("/status").json()["cache"]["l1"]["entries"] == 1

    client.delete("/cache")

    assert client.get(URL.format("technology")).headers["X-Cache"] == "MISS"
    assert len(screener.calls) == 2


def test_stock_routes_are_unaffected(client, screener, clock, fake_yfinance):
    # /stock/{ticker} still reads "sector" as an (unknown) symbol.
    assert client.get("/stock/sector").status_code == 404
    assert screener.calls == []


# --------------------------------------------------------------------------
# The screener fetch seeds /stock/{symbol} for the stocks it ranks
# --------------------------------------------------------------------------
def snapshot_of(q: dict, sector: str) -> dict:
    """The /stock/{symbol} body a `.info` carrying the quote's values gives."""
    return {
        "ticker": q["symbol"], "sector": sector, "fulldayPrice": q["regularMarketPrice"],
        "currency": q["currency"], "symbol": q["symbol"], "language": q["language"],
        "longName": q.get("longName") or q.get("shortName"), "exchange": q["exchange"],
        "market": q["market"], "displayName": q.get("displayName") or q.get("shortName"),
    }


def test_the_snapshot_right_after_is_the_performer_at_no_cost(client, screener, clock):
    top = quote("NVDA", 4.25, regularMarketPrice=180.5, displayName="NVIDIA")
    screener.response = {"quotes": [top]}
    performer = client.get(URL.format("technology")).json()["performers"][0]
    before = stock_router._limiter.remaining()

    resp = client.get("/stock/NVDA")

    assert resp.status_code == 200
    assert resp.headers["X-Cache"] == "HIT"
    assert stock_router._limiter.remaining() == before  # no .info call
    body = resp.json()
    assert body == snapshot_of(top, "Technology")
    assert (body["fulldayPrice"], body["longName"], body["exchange"], body["currency"]) == (
        performer["price"], performer["name"], performer["exchange"], performer["currency"])


def test_a_seeded_snapshot_equals_the_one_a_info_fetch_gives(client, screener, clock, fake_yfinance):
    top = quote("NVDA", 4.25, displayName="NVIDIA")
    screener.response = {"quotes": [top]}
    client.get(URL.format("technology"))
    seeded = client.get("/stock/NVDA").json()

    client.delete("/cache")
    # `.info` = quoteSummary (incl. sector) merged with the v7 quote, whose
    # fields are the screener's
    fake_yfinance.info_payload = {**top, "sector": "Technology", "previousClose": 95.0, "currentPrice": 100.0}
    fetched = client.get("/stock/NVDA")

    assert fetched.headers["X-Cache"] == "MISS"
    assert fetched.json() == seeded


def test_the_ranked_rows_are_seeded_and_only_those(client, screener, clock):
    screener.response = {"quotes": quotes(25)}  # the top 20 are S05..S24

    client.get(URL.format("technology"))

    for i in range(25):
        info = client.get(f"/status/S{i:02d}").json()["info"]
        if i >= 5:
            assert info["source"] == "sector-screener" and info["ttlSeconds"] == 300, i
        else:
            assert info is None, i


def test_the_seeded_sector_is_the_one_screened(client, screener, clock):
    screener.response = {"quotes": [quote("XOM", 1.0)]}

    client.get(URL.format("energy"))

    assert client.get("/stock/XOM").json()["sector"] == "Energy"


def test_status_tells_a_seeded_snapshot_from_a_fetched_one(client, screener, clock, fake_yfinance):
    fake_yfinance.info_payload = {**quote("AAA", 1.0), "sector": "Technology"}
    client.get("/stock/AAA")
    assert client.get("/status/AAA").json()["info"]["source"] == "info"

    screener.response = {"quotes": [quote("AAA", 1.0)]}
    client.get(URL.format("technology"))

    assert client.get("/status/AAA").json()["info"]["source"] == "sector-screener"


def test_analyst_figures_are_left_alone(client, screener, clock, fake_yfinance):
    fake_yfinance.info_payload = {**quote("AAA", 1.0), "sector": "Technology", "recommendationKey": "buy"}
    client.get("/stock/AAA/insights")
    insights_before = client.get("/status/AAA").json()["insights"]

    clock.advance(60)
    screener.response = {"quotes": [quote("AAA", 1.0)]}
    client.get(URL.format("technology"))

    view = client.get("/status/AAA").json()
    assert view["info"]["source"] == "sector-screener"
    assert view["insights"]["storedAt"] == insights_before["storedAt"]  # not rewritten
    resp = client.get("/stock/AAA/insights")
    assert resp.headers["X-Cache"] == "HIT"
    assert resp.json()["recommendation"]["recommendationKey"] == "buy"


def test_insights_without_an_entry_still_make_their_own_info_fetch(client, screener, clock, fake_yfinance):
    screener.response = {"quotes": [quote("AAA", 1.0)]}
    client.get(URL.format("technology"))
    fake_yfinance.info_payload = {**quote("AAA", 1.0), "sector": "Technology", "recommendationKey": "hold"}

    resp = client.get("/stock/AAA/insights")

    assert resp.headers["X-Cache"] == "MISS"
    assert resp.json()["recommendation"]["recommendationKey"] == "hold"
    assert client.get("/status/AAA").json()["info"]["source"] == "info"  # that fetch rewrote the snapshot too


@pytest.mark.parametrize(
    "missing",
    [{"language": None}, {"market": None}, {"exchange": ""}, {"currency": None},
     {"regularMarketPrice": None}, {"regularMarketPrice": float("nan")}, {"longName": None, "shortName": None}],
    ids=["language", "market", "exchange", "currency", "price", "price-nan", "names"],
)
def test_an_incomplete_quote_is_not_seeded(client, screener, clock, fake_yfinance, missing):
    screener.response = {"quotes": [quote("AAA", 1.0, **missing)]}
    client.get(URL.format("technology"))
    assert client.get("/status/AAA").json()["info"] is None

    fake_yfinance.info_payload = {**quote("AAA", 1.0), "sector": "Technology"}
    resp = client.get("/stock/AAA")

    assert resp.headers["X-Cache"] == "MISS"  # the snapshot comes from .info, as before


def test_a_seeded_snapshot_lives_the_snapshot_ttl(client, screener, clock, fake_yfinance):
    screener.response = {"quotes": [quote("AAA", 1.0, regularMarketPrice=100.0)]}
    client.get(URL.format("technology"))
    fake_yfinance.info_payload = {**quote("AAA", 1.0, regularMarketPrice=101.0), "sector": "Technology"}

    clock.advance(299)
    assert client.get("/stock/AAA").json()["fulldayPrice"] == 100.0
    clock.advance(2)
    resp = client.get("/stock/AAA")

    assert resp.headers["X-Cache"] == "MISS"
    assert resp.json()["fulldayPrice"] == 101.0


def test_a_cached_top_performers_list_does_not_reseed(client, screener, clock, fake_yfinance):
    screener.response = {"quotes": [quote("AAA", 1.0)]}
    client.get(URL.format("technology"))
    fake_yfinance.info_payload = {**quote("AAA", 1.0, regularMarketPrice=101.0), "sector": "Technology"}

    clock.advance(6 * 60)  # snapshot expired, list still fresh
    assert client.get(URL.format("technology")).headers["X-Cache"] == "HIT"
    resp = client.get("/stock/AAA")

    assert resp.headers["X-Cache"] == "MISS"
    assert resp.json()["fulldayPrice"] == 101.0


def test_a_remembered_unknown_symbol_is_replaced(client, screener, clock, fake_yfinance):
    fake_yfinance.info_payload = {}
    assert client.get("/stock/NEWCO").status_code == 404

    screener.response = {"quotes": [quote("NEWCO", 9.0)]}
    client.get(URL.format("technology"))

    resp = client.get("/stock/NEWCO")
    assert (resp.status_code, resp.headers["X-Cache"]) == (200, "HIT")


def test_seeding_costs_nothing_and_leaves_the_list_headers_alone(client, screener, clock):
    screener.response = {"quotes": quotes(20)}
    before = stock_router._limiter.remaining()

    resp = client.get(URL.format("technology"))

    assert resp.headers["X-Cache"] == "MISS"
    assert stock_router._limiter.remaining() == before - 1
    assert client.get("/status").json()["cache"]["l1"]["entries"] == 21  # the list + 20 snapshots


def test_a_watchlist_of_seeded_stocks_is_served_from_the_cache(client, screener, clock):
    screener.response = {"quotes": quotes(20)}
    client.get(URL.format("technology"))
    watchlist = client.post("/watchlist", json={"userId": "u1", "watchListName": "hot", "symbols": ["S19", "S18"]}).json()

    resp = client.get(f"/watchlist/{watchlist['watchListId']}")

    assert resp.headers["X-Cache"] == "HIT"
    assert [resp.json()["symbols"][p]["sector"] for p in ("1", "2")] == ["Technology", "Technology"]


def test_no_seeding_with_the_cache_disabled(client, screener, clock, monkeypatch, fake_yfinance):
    monkeypatch.setattr(stock_router, "CACHE_ENABLED", False)
    screener.response = {"quotes": [quote("AAA", 1.0)]}
    client.get(URL.format("technology"))
    fake_yfinance.info_payload = {**quote("AAA", 1.0), "sector": "Technology"}

    before = stock_router._limiter.remaining()
    resp = client.get("/stock/AAA")

    assert resp.headers["X-Cache"] == "BYPASS"
    assert stock_router._limiter.remaining() == before - 2  # a real .info fetch
