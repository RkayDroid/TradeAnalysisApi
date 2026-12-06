"""
The process-wide store singletons, in one place so that the routers can
share them without importing each other (the user router lists a user's
watchlists; the watchlist router checks that a user exists).

Both live in the SQLite state database, `MWL_STATE_DB` (default
`.cache/market_watch_state.sqlite`, next to the L2 cache file but
independent of it: cache entries expire, get evicted and can be cleared
with `DELETE /cache`; this file holds stored state and does none of
that). `:memory:` gives an empty, process-private database. If the file
cannot be opened the import fails with a message naming the variable -
running without persistence would silently lose every write.
"""

import os

from state_db import StateDatabase
from portfolio_store import SqlitePortfolioStore
from user_store import SqliteUserStore
from watchlist_store import SqliteWatchlistStore

STATE_DB_PATH = os.environ.get("MWL_STATE_DB", os.path.join(os.environ.get("MWL_CACHE_DIR", ".cache"),
                                                            "market_watch_state.sqlite"))

db = StateDatabase(STATE_DB_PATH)
users = SqliteUserStore(db)
watchlists = SqliteWatchlistStore(db)
portfolios = SqlitePortfolioStore(db)


def state_stats() -> dict:
    """Where the stored state lives and how much there is; used by /status."""
    return {
            **db.stats(),
            "users": len(users),
            "watchlists": len(watchlists),
            "portfolios": len(portfolios),
            "portfolio_lots": portfolios.lot_count(),
        }

