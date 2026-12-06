"""
Sector endpoints.

    GET /sector                                   the sectors Yahoo classifies equities into   [{key, name}]
    GET /sector/{sector}/top-performers?limit=&period=&market=
                                                  a sector's best stocks today or over the
                                                  last year, by size band, hourly               [{rank, symbol, ...}]

`/sector` is served from the taxonomy in `sectors.py`: no upstream call,
no cache, no `X-Cache` header. The top performers come from one Yahoo
screener call per sector, period and market-cap band, cached until the
next clock hour (`stock_router.fetch_top_performers`, where all yfinance
access and the cache policy live).

A top-level `/sector` prefix rather than `/stock/...`, because
`/stock/{ticker}` would capture `/stock/sectors` as a symbol.
"""

from fastapi import APIRouter, HTTPException, Path, Query, Response

from sectors import SECTORS, find_sector
from stock_router import (
    DEFAULT_MARKET_CAP,
    DEFAULT_PERFORMANCE_PERIOD,
    TOP_PERFORMERS_MARKET_CAPS,
    TOP_PERFORMERS_MAX,
    TOP_PERFORMERS_MIN_PRICE,
    TOP_PERFORMERS_RANKINGS,
    TOP_PERFORMERS_REGION,
    MarketCap,
    PerformancePeriod,
    cache_trace,
    fetch_top_performers,
)

router = APIRouter(prefix="/sector", tags=["Sectors"])

DEFAULT_TOP_PERFORMERS = 10


@router.get("")
def list_sectors():
    """The sectors Yahoo Finance classifies equities into, ordered by name.

    Response::

        {
          "count": 11,
          "sectors": [
            {"key": "basic-materials", "name": "Basic Materials"},
            {"key": "communication-services", "name": "Communication Services"},
            ...
            {"key": "utilities", "name": "Utilities"}
          ]
        }

    * `name` is what `/stock/{symbol}` serves as `sector` (Yahoo's display
      name); `key` is Yahoo's URL-safe id for the same sector.
    * ETFs, indices and funds belong to no sector (their `sector` is null).
    * Upstream cost: none - the list ships with the service, so it is
      served even when the hourly budget is exhausted or Yahoo is down.
    """
    return {"count": len(SECTORS), "sectors": [sector.as_json() for sector in SECTORS]}


@router.get("/{sector}/top-performers")
def get_top_performers(
    response: Response,
    sector: str = Path(..., description="A sector key or name from GET /sector, case-insensitive."),
    limit: int = Query(
        DEFAULT_TOP_PERFORMERS,
        ge=1,
        le=TOP_PERFORMERS_MAX,
        description=f"How many stocks, best first (1-{TOP_PERFORMERS_MAX}, default {DEFAULT_TOP_PERFORMERS}).",
    ),
    period: PerformancePeriod = Query(
        DEFAULT_PERFORMANCE_PERIOD,
        description=(
            "What the ranking measures: `today` = today's session change, `last-year` = the change over "
            "the last 52 weeks. Case-insensitive. Default `today`."
        ),
    ),
    market: MarketCap = Query(
        DEFAULT_MARKET_CAP,
        description=(
            "Which companies compete, by market cap: `small` = $300M-$2B, `mid` = $2B-$10B, "
            "`large` = $10B and more, `mid-large` = $2B and more (mid and large together) "
            "(lower bound inclusive, upper exclusive). Case-insensitive. Default `mid-large`."
        ),
    ),
):
    """A sector's best-performing stocks of one size band - ranked by
    today's session change (`period=today`, the default) or by the change
    over the last 52 weeks (`period=last-year`) - refreshed hourly.
    Without `period` / `market` this is the same list as before those
    parameters existed (today, market cap >= $2B), except that rows whose
    own market cap or price contradicts the filters are no longer served.

    Response::

        {
          "sector": {"key": "technology", "name": "Technology"},
          "period": "today",
          "market": "mid-large",
          "rankedBy": "changePercent",
          "region": "us",
          "filters": {"minMarketCap": 2000000000, "maxMarketCap": null, "minPrice": 5},
          "asOf": "2026-11-16T15:00:04Z",
          "nextRefreshAt": "2026-11-16T16:00:00Z",
          "count": 10,
          "performers": [
            {"rank": 1, "symbol": "XYZ", "name": "Xyz Corp", "price": 51.2, "change": 4.1,
             "changePercent": 8.7, "previousClose": 47.1, "fiftyTwoWeekChangePercent": 63.2,
             "marketCap": 12000000000, "volume": 8100000, "currency": "USD", "exchange": "NMS",
             "marketState": "REGULAR", "marketTime": "2026-11-16T14:59:58Z"},
            ...
          ]
        }

    * `period`: `today` ranks by `changePercent` (latest price vs the
      previous close; before the open and at weekends, the last
      session's - `marketState` / `marketTime` show it); `last-year` by
      `fiftyTwoWeekChangePercent` (price change over 52 weeks, as Yahoo
      computes it - not derived from `/historic`'s dividend-adjusted
      closes, so the two can differ slightly).
      `rankedBy` names the field the ranking uses. Every row carries both
      figures, in percent (8.7 = +8.7 %); a missing one is null and ranks
      last.
    * `market`: the size band competing - `small` $300M-$2B, `mid`
      $2B-$10B, `large` $10B+, or `mid-large` $2B+ (mid and large
      together; the default) (`filters`: `minMarketCap` inclusive,
      `maxMarketCap` exclusive, null = no upper bound). Every band is
      US-listed stocks of the sector priced at least $5. `mid-large` is
      its own list, not a merge of `mid` and `large`.
    * Every served row's own `marketCap` and `price` agree with
      `filters`: Yahoo's screener filters on its own intraday figures,
      which for some stocks (e.g. several share classes) disagree with
      the quote, so Yahoo is asked for 50 rows, contradicting ones are
      dropped and the best 20 of the rest kept (a missing value is not a
      contradiction).
    * The best performers can be negative - they are still the best.
      Fewer than `limit` rows when fewer stocks qualify.
    * `sector` is a key or a name from `GET /sector`, case-insensitive;
      an unknown one is 404; `limit` outside 1-20 or an unknown `period`
      / `market` is 422 - all before any upstream call.
    * Refresh: on demand, on the clock - the first request after each
      full hour asks Yahoo (one screener call per sector, period and
      market, whatever the `limit`); every other request that hour is
      served from the cache. `asOf` says when Yahoo was asked,
      `nextRefreshAt` when the data is next due, the `Age` header the
      same as `asOf` in seconds. When the budget is exhausted or Yahoo
      fails, the previous hour's data is served with `X-Cache: STALE`
      (for up to an hour), otherwise 429/502.
    * Each screener call also refreshes the `/stock/{symbol}` snapshot of
      the stocks it ranks, so for the next 5 minutes `/stock/{symbol}`
      shows the same price, name, exchange, currency and sector, as a
      cache hit (analyst figures are left as they are).
    """
    found = find_sector(sector)
    if found is None:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown sector '{sector}'. Use a key or name from GET /sector.",
        )
    with cache_trace() as trace:
        top = fetch_top_performers(found.key, found.name, period, market)
    trace.apply(response)
    response.headers["Age"] = str(top.age_seconds)
    performers = top.performers[:limit]
    caps = TOP_PERFORMERS_MARKET_CAPS[market]
    return {
        "sector": found.as_json(),
        "period": period.value,
        "market": market.value,
        "rankedBy": TOP_PERFORMERS_RANKINGS[period].performer_field,
        "region": TOP_PERFORMERS_REGION,
        "filters": {
            "minMarketCap": caps.minimum,
            "maxMarketCap": caps.maximum,
            "minPrice": TOP_PERFORMERS_MIN_PRICE,
        },
        "asOf": top.as_of,
        "nextRefreshAt": top.next_refresh_at,
        "count": len(performers),
        "performers": performers,
    }
