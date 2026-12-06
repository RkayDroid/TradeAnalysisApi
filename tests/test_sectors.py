"""GET /sector - the sector taxonomy served from `sectors.py`."""

import re

from yfinance.const import EQUITY_SCREENER_EQ_MAP, SECTOR_INDUSTY_MAPPING

import stock_router
from sectors import SECTORS

EXPECTED = [
    {"key": "basic-materials", "name": "Basic Materials"},
    {"key": "communication-services", "name": "Communication Services"},
    {"key": "consumer-cyclical", "name": "Consumer Cyclical"},
    {"key": "consumer-defensive", "name": "Consumer Defensive"},
    {"key": "energy", "name": "Energy"},
    {"key": "financial-services", "name": "Financial Services"},
    {"key": "healthcare", "name": "Healthcare"},
    {"key": "industrials", "name": "Industrials"},
    {"key": "real-estate", "name": "Real Estate"},
    {"key": "technology", "name": "Technology"},
    {"key": "utilities", "name": "Utilities"},
]


# --------------------------------------------------------------------------
# The endpoint
# --------------------------------------------------------------------------
def test_lists_the_eleven_sectors_ordered_by_name(client):
    resp = client.get("/sector")

    assert resp.status_code == 200
    assert resp.json() == {"count": 11, "sectors": EXPECTED}


def test_no_upstream_call_no_budget_no_cache_header(client, fake_yfinance):
    before = stock_router._limiter.remaining()

    resp = client.get("/sector")

    assert resp.status_code == 200
    assert fake_yfinance.calls == []
    assert stock_router._limiter.remaining() == before
    assert "X-Cache" not in resp.headers
    assert stock_router.cache_stats()["l1"]["entries"] == 0


def test_served_with_the_budget_exhausted_and_yahoo_down(client, fake_yfinance, monkeypatch):
    monkeypatch.setattr(stock_router._limiter, "max_calls", 0)
    fake_yfinance.raise_on_history = RuntimeError("Yahoo is down")

    resp = client.get("/sector")

    assert resp.status_code == 200
    assert resp.json()["count"] == 11


def test_served_with_the_cache_disabled(client, monkeypatch):
    monkeypatch.setattr(stock_router, "CACHE_ENABLED", False)

    assert client.get("/sector").json() == {"count": 11, "sectors": EXPECTED}


def test_repeated_requests_return_independent_bodies(client):
    first = client.get("/sector").json()
    first["sectors"].clear()

    assert client.get("/sector").json()["sectors"] == EXPECTED


def test_does_not_shadow_or_get_shadowed_by_stock_routes(client, fake_yfinance):
    # /stock/{ticker} is unaffected: "SECTOR" is just an (unknown) symbol there.
    assert client.get("/stock/sector").status_code == 404
    assert client.get("/sector").status_code == 200


def test_listed_in_openapi_under_sectors_tag(client):
    operation = client.get("/openapi.json").json()["paths"]["/sector"]["get"]

    assert operation["tags"] == ["Sectors"]


# --------------------------------------------------------------------------
# The taxonomy itself, and that it still agrees with yfinance
# --------------------------------------------------------------------------
def test_keys_and_names_are_unique_and_keys_url_safe():
    keys = [s.key for s in SECTORS]
    names = [s.name for s in SECTORS]

    assert len(set(keys)) == len(keys) == 11
    assert len(set(names)) == len(names) == 11
    assert all(re.fullmatch(r"[a-z]+(-[a-z]+)*", key) for key in keys)
    assert names == sorted(names)


def test_names_are_the_values_the_screener_accepts():
    # The screener's `sector` filter rejects anything else (client-side,
    # before a request) - the future sector-movers endpoint depends on it.
    assert {s.name for s in SECTORS} == set(EQUITY_SCREENER_EQ_MAP["sector"])


def test_keys_match_yfinance_sector_table():
    # yfinance's sector table is keyed by display name in recent releases
    # ("Basic Materials") and by key in older ones ("basic-materials",
    # 0.2.65 and before). Its own name -> key rule (`SECTOR_INDUSTY_MAPPING_LC`,
    # absent from older releases, hence repeated here) leaves a key as it
    # is, so comparing slugs works with either.
    def slug(name: str) -> str:
        return name.lower().replace("& ", "").replace("- ", "").replace(", ", " ").replace(" ", "-")

    assert {s.key for s in SECTORS} == {slug(sector) for sector in SECTOR_INDUSTY_MAPPING}
    assert all(s.key == slug(s.name) for s in SECTORS)

