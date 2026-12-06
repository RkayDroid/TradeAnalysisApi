import os
import secrets
from typing import Optional

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from portfolio_router import router as portfolio_router
from sector_router import router as sector_router
from stock_router import cache_stats, clear_cache, router as stock_router, symbol_cache_view, upstream_budget
from stores import state_stats
from user_router import router as user_router
from watchlist_router import router as watchlist_router

app = FastAPI(
    title="Market Watch Lite API",
    version="3.12.0",
    description=(
        "Stock snapshot, analyst insights and OHLC price history backed by yfinance, the list of sectors and each "
        "sector's top performers today, plus registered users, their watchlists and their portfolios (persisted in "
        "SQLite). Upstream results are cached per result in two tiers (memory + SQLite; TTL, stale-if-error; see "
        "the X-Cache header) and rate limited to stay inside Yahoo Finance's free-tier budget."
    ),
)

# If set, DELETE /cache requires the same value in an X-Admin-Token header.
# Unset (the default for local development) leaves the route open.
ADMIN_TOKEN = os.environ.get("MWL_ADMIN_TOKEN") or None


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173",
                   "http://localhost:5174",
                   "http://localhost:5175",
                   "http://localhost:5176" ],  # Match your frontend URL
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Browsers only let page scripts read CORS-safelisted response headers
    # unless they are listed here: X-Cache (HIT / MISS / STALE) and Age
    # (seconds since the data was fetched from Yahoo, on /insights and
    # /sector/{sector}/top-performers).
    expose_headers=["X-Cache", "Age"],
)
app.include_router(stock_router)
app.include_router(sector_router)
app.include_router(user_router)
app.include_router(watchlist_router)
app.include_router(portfolio_router)


@app.get("/status")
def get_status():
    """Liveness, the remaining hourly upstream budget, the cache (counters
    and both tiers) and where the stored state lives."""
    return {
        "status": "online",
        "message": "API is running successfully",
        "upstream_budget": upstream_budget(),
        "cache": cache_stats(),
        "state": state_stats(),
    }


@app.get("/status/{symbol}")
def get_symbol_status(symbol: str):
    """What the cache holds for one symbol - read-only: no upstream call,
    and the cache is left exactly as it was (no LRU touch, no promotion,
    no counters).

    Response::

        {
          "symbol": "AAPL",
          "cacheEnabled": true,
          "info":     {"unknownSymbol": false, "source": "info", "state": "fresh",
                       "storedAt": "2026-10-21T18:03:12Z", "expiresAt": "2026-10-21T18:08:12Z",
                       "ageSeconds": 41, "ttlSeconds": 300, "tiers": ["l1", "l2"]},
          "insights": {"unknownSymbol": false, "state": "fresh", ..., "ttlSeconds": 86400, ...},
          "alias": null,
          "charts": [
            {"interval": "1d", "firstDay": "2026-10-02", "dayAfter": "2026-10-17", "bars": 11,
             "state": "stale", ...}
          ]
        }

    * `state`: `fresh` (served without an upstream call) or `stale`
      (expired, still served if Yahoo cannot be reached); entries past
      the stale allowance are not listed.
    * `unknownSymbol: true` marks a remembered "Yahoo has no such symbol".
    * `info.source`: `info` when the snapshot came from a `.info` fetch,
      `sector-screener` when a top-performers fetch seeded it.
    * `tiers`: `l1` (memory) and/or `l2` (disk) - after a restart, only
      `l2` until the entry is next read.
    * A symbol with nothing cached is `200` with every section empty.
    """
    return symbol_cache_view(symbol)


@app.delete("/cache", tags=["Cache"])
def delete_cache(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """Empty the upstream cache - both tiers, L1 memory and L2 disk -
    and reset its counters. The next request for anything is a live
    call again (`X-Cache: MISS`).

    Users, watchlists and portfolios are NOT affected: they are stored
    state in a separate database, not cache entries.

    Response::

        {"cleared": {"l1": 14, "l2": 14}, "cache": {...as in /status...}}

    401 if `MWL_ADMIN_TOKEN` is configured and the `X-Admin-Token` header
    does not match it.
    """
    if ADMIN_TOKEN is not None and not (x_admin_token and secrets.compare_digest(x_admin_token, ADMIN_TOKEN)):
        raise HTTPException(status_code=401, detail="X-Admin-Token header missing or wrong.")
    return {"cleared": clear_cache(), "cache": cache_stats()}
