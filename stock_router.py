"""
Stock endpoints.

    GET /stock/{symbol}                         snapshot: name, sector, price, exchange...
    GET /stock/{symbol}/insights                analyst consensus, price targets, financial health
    GET /stock/{symbol}/historic?period=        OHLC series (hourly / daily / fortnightly / monthly)
                              &referenceDate=   ...the window ends on that date (or on each of up to 5
                                                comma-separated dates) instead of today

The window is defined by one rule (`_resolve_window`):

    D' = the last trading day on or before `referenceDate` (default: today)

    DAY        the session on D'
    WEEK       the 5 sessions ending on D'
    MONTH      the 30 calendar days ending on D'
    HALF_YEAR  182 days         "
    YEAR       365 days         "
    FIVE_YEAR  5 years          "

Every record carries the bar's open / high / low / close, so the window's
traded extremes are `max(high)` / `min(low)` over the series, and the
response carries `referenceDate` (what was asked, or today) and `window`
(what was served, `start`..`end` inclusive, exchange-local dates).

Upstream access goes through three choke points - `_fetch_info` (`.info`,
two Yahoo requests), `_fetch_window` (one chart request per window) and
`fetch_top_performers` (one screener request per sector, period and
market-cap band, for `/sector/{sector}/top-performers` in
sector_router.py) - all behind a
per-result TTL cache (`cache.py`; L1 memory over an L2 SQLite file that
survives restarts). Every per-symbol key starts with the symbol, so
everything cached for one symbol shares the `{SYMBOL}:` prefix
(`/status/{symbol}` lists it); sector entries live under a lower-case
`sector:` prefix no (upper-cased) symbol can produce:

    {SYMBOL}:info                                     snapshot fields of .info         SNAPSHOT_TTL (5 min)
    {SYMBOL}:insights                                 insights fields of .info         INSIGHTS_TTL (24 h)
    {SYMBOL}:chart:{interval}:{first_day}:{day_after} one chart window, as fetched     open / closed window TTL
    {SYMBOL}:alias                                    BRK.B -> BRK-B, learned from the dash retry
    sector:{key}:top-performers:{period}:{region}:{min_cap}:{max_cap}:{price}
                                                      one screener result, ranked      until the next clock hour

* `info` and `insights` are two entries derived from ONE `.info` fetch
  (`_INFO_KINDS`): whichever endpoint misses makes the fetch, and the
  fetch rewrites both. So the insights are refreshed every time the
  snapshot is, and only insights-only traffic ever sees them up to
  INSIGHTS_TTL old (their `asOf` says how old).
* `info` has a second writer: a sector's top-performers screener fetch
  seeds the snapshot of every stock it ranks (`_seed_snapshots`), with the
  same TTL, so `/stock/{symbol}` right after the list shows the same price
  and costs nothing. It leaves `insights` alone (analyst figures change
  at most daily); `/status/{symbol}` shows which writer an `info` came
  from (`source`).

* A window is keyed by the exact dates `_load_window` asks for, so the
  same request repeated within the TTL is free, and a `referenceDate`
  window ending before today is served from memory for a day (bars are
  final; the TTL is not infinite because `auto_adjust` rewrites history
  after a dividend or split). Windows that touch today, and snapshots,
  stay fresh for minutes. Unknown symbols are remembered briefly too (in
  both `.info` entries), so a client polling a typo cannot drain the
  budget.
* When the budget is exhausted or Yahoo fails (429 / 502) and an
  expired entry is still around (up to `STALE_MAX_AGE_SECONDS` past its
  expiry), the stale value is served instead of the error.
* Concurrent misses on one key make one upstream call (single-flight);
  for `.info` the lock is per symbol, shared by both entries.
* Every response that touched the cache carries `X-Cache: HIT | MISS |
  STALE` (a HIT may come from either tier); JSON bodies are unchanged.
  `/status` reports the counters and both tiers' details.

The cache only ever avoids calls; the sliding-window rate limiter in
`rate_limit.py` still hard-caps the real ones per hour and answers 429
beyond that. All TTLs and the bound are environment-configurable (see
"Cache policy" below).
"""

import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

import numpy as np
import pandas as pd
import yfinance as yf
from fastapi import APIRouter, HTTPException, Query, Response
from yfinance.exceptions import YFException, YFRateLimitError, YFTickerMissingError

from cache import DEFAULT_DISK_MAX_MB, DEFAULT_MAX_ENTRIES, TieredCache, env_seconds
from rate_limit import RateLimitExceeded, SlidingWindowRateLimiter

router = APIRouter(prefix="/stock", tags=["Stock Data"])

# --------------------------------------------------------------------------
# Upstream budget
#
# yfinance talks to Yahoo Finance's free, unauthenticated endpoints, which
# are informally capped around 2000 requests/hour per source IP. Every
# upstream call made by this module acquires a slot from the limiter first;
# when the hourly budget is gone the API answers 429 immediately instead
# of hammering Yahoo and risking an IP block.
# --------------------------------------------------------------------------
UPSTREAM_CALL_BUDGET_PER_HOUR = 1800  # 10% safety margin under the 2000/hr informal cap

_limiter = SlidingWindowRateLimiter(max_calls=UPSTREAM_CALL_BUDGET_PER_HOUR, window_seconds=3600)

# --------------------------------------------------------------------------
# Cache policy
#
# How long each kind of upstream result stays fresh (seconds). Every value
# can be overridden with the environment variable named next to it.
# MWL_CACHE_ENABLED=0 bypasses the cache altogether (every call live,
# `X-Cache: BYPASS`); MWL_DISK_CACHE_MAX_MB=0 runs L1-only.
# --------------------------------------------------------------------------
CACHE_ENABLED = os.environ.get("MWL_CACHE_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
# `.info` snapshot fields (`{SYMBOL}:info`): `fulldayPrice` moves during
# the session. 5 minutes means a 50-symbol watchlist polled continuously
# costs 100 calls per 5 minutes (1200/hour) instead of 100 per view.
SNAPSHOT_TTL_SECONDS = env_seconds("MWL_SNAPSHOT_TTL_SECONDS", 300)
# `.info` insights fields (`{SYMBOL}:insights`): analyst consensus, price
# targets and financials change at most daily. Every `.info` fetch (e.g.
# each snapshot refresh) rewrites them anyway; this TTL only bounds how old
# they get for a symbol nobody asks a snapshot of - 50 symbols polled on
# /insights alone cost ~4 calls/hour instead of 1200.
INSIGHTS_TTL_SECONDS = env_seconds("MWL_INSIGHTS_TTL_SECONDS", 24 * 3600)
# A sector's top performers (`sector:{key}:top-performers:...`) are
# refreshed on the clock: an entry stays fresh until the next multiple of
# this interval (default: the top of the next hour), whenever it was
# fetched - so every sector shows the same "as of the hour" edition. 11
# sectors cost at most 11 calls per interval, and none when nobody asks.
TOP_PERFORMERS_REFRESH_SECONDS = env_seconds("MWL_TOP_PERFORMERS_REFRESH_SECONDS", 3600) or 3600
# A chart window that reaches today: the running bar changes.
OPEN_WINDOW_TTL_SECONDS = env_seconds("MWL_OPEN_WINDOW_TTL_SECONDS", 300)
# A chart window that ends before today (UTC): every exchange's session on
# that date has closed, so the bars are final - except that `auto_adjust`
# rewrites the whole history after a dividend or split, hence a day rather
# than forever.
CLOSED_WINDOW_TTL_SECONDS = env_seconds("MWL_CLOSED_WINDOW_TTL_SECONDS", 24 * 3600)
# "Yahoo knows no such symbol" (snapshot None / empty window): short, a typo
# is usually corrected quickly, but long enough that a polling client
# cannot drain the budget on it.
NEGATIVE_TTL_SECONDS = env_seconds("MWL_NEGATIVE_TTL_SECONDS", 600)
# How long past its expiry an entry may still be served when the upstream
# is unavailable (budget exhausted / Yahoo 429 / any 502).
STALE_MAX_AGE_SECONDS = env_seconds("MWL_STALE_MAX_AGE_SECONDS", 3600)
# The cache is two tiers (cache.py): L1 in memory, bounded by entry count
# (the largest entry, a FIVE_YEAR daily window, is ~1300 rows / ~100 KB);
# L2 a SQLite file, bounded by bytes, whose only purpose is to survive
# restarts - entries come back with their original expiry, so a restart
# never revives anything as fresh, at most as stale.
CACHE_MAX_ENTRIES = int(env_seconds("MWL_CACHE_MAX_ENTRIES", DEFAULT_MAX_ENTRIES)) or DEFAULT_MAX_ENTRIES
DISK_CACHE_MAX_MB = env_seconds("MWL_DISK_CACHE_MAX_MB", DEFAULT_DISK_MAX_MB)
CACHE_DIR = os.environ.get("MWL_CACHE_DIR", ".cache")

_cache = TieredCache(
    max_entries=CACHE_MAX_ENTRIES,
    # a disabled cache opens no file
    disk_path=os.path.join(CACHE_DIR, "market_watch_cache.sqlite") if CACHE_ENABLED else None,
    disk_max_bytes=int(DISK_CACHE_MAX_MB * 1024 * 1024),
    stale_max_age=STALE_MAX_AGE_SECONDS,
)

# --------------------------------------------------------------------------
# Cache keys: "{SYMBOL}:{kind}[:{part}...]"
#
# Symbols are upper-cased and kinds lower-case, so no symbol's keys can be
# mistaken for another's - not even for inputs containing ":" ("AA:PL"
# yields "AA:PL:info", which the "AA" view skips: "PL" is no kind).
# --------------------------------------------------------------------------
KIND_INFO = "info"
KIND_INSIGHTS = "insights"
KIND_CHART = "chart"
KIND_ALIAS = "alias"


def _key(ticker: str, kind: str, *parts: str) -> str:
    return ":".join((ticker, kind, *parts))


class Period(str, Enum):
    """Look-back window accepted by /historic (case-insensitive)."""

    DAY = "DAY"
    WEEK = "WEEK"
    MONTH = "MONTH"
    HALF_YEAR = "HALF_YEAR"
    YEAR = "YEAR"
    FIVE_YEAR = "FIVE_YEAR"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            normalised = value.strip().upper()
            for member in cls:
                if member.value == normalised:
                    return member
        return None


# --------------------------------------------------------------------------
# The window rule
#
# Short periods count SESSIONS (what every "1D / 5D" chart button means),
# long periods count CALENDAR time ending on the last session ("1M / 6M /
# 1Y / 5Y"). Both kinds end on D', the last trading day on or before the
# reference date, so a weekend or holiday reference date resolves to the
# session before it instead of coming back empty.
# --------------------------------------------------------------------------
_SESSIONS = {
    Period.DAY: 1,
    Period.WEEK: 5,
}

_CALENDAR_DAYS = {
    Period.MONTH: 30,
    Period.HALF_YEAR: 182,
    Period.YEAR: 365,
    Period.FIVE_YEAR: 5 * 365 + 2,
}

# Calendar days the window nominally spans (a session-counted period's
# sessions fit in this many days when there are no holidays); used to size
# the upstream call and to check intraday retention.
_NOMINAL_SPAN_DAYS = {
    Period.DAY: 1,
    Period.WEEK: 7,
    **_CALENDAR_DAYS,
}

# D' is found by looking at the bars Yahoo returns, so the call reaches this
# many days further back than the nominal span. 14 days covers every known
# exchange closure (long weekend + holiday, Golden Week, the 2001 NYSE
# closure) and lets a WEEK that straddles holidays still find 5 sessions.
RESOLUTION_LOOKBACK_DAYS = 14

HOURLY_INTERVAL = "60m"
DAILY_INTERVAL = "1d"

# Yahoo keeps hourly bars for ~730 days only (yfinance encodes the same
# limit). A DAY window starting earlier than that can never be served, so
# it is rejected (422) before any upstream call; the resolution look-back
# is clamped to the horizon because Yahoo rejects a `start` beyond it
# outright.
HOURLY_RETENTION_DAYS = 730

# `referenceDate` accepts a comma-separated list; each date is one upstream
# call, so the list is capped.
MAX_REFERENCE_DATES = 5
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Marks a frame with the symbol Yahoo actually answered for (e.g. "BRK-B"
# when the client asked for "BRK.B"). pandas `attrs` survive slicing.
YAHOO_SYMBOL_ATTR = "yahoo_symbol"


# --------------------------------------------------------------------------
# Upstream access: one choke point for error mapping, one for chart calls
# --------------------------------------------------------------------------
def _upstream(fetch_fn: Callable[[], object]):
    """Run a live upstream fetch and normalise its failure modes (limiter
    exhaustion, yfinance errors, anything unexpected) into HTTP errors.
    `fetch_fn` must call `_limiter.try_acquire()` before each real HTTP
    request."""
    try:
        return fetch_fn()
    except RateLimitExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail=(
                "Local upstream call budget for yfinance/Yahoo Finance is "
                f"exhausted for this hour. Retry in ~{exc.retry_after_seconds:.0f}s."
            ),
        ) from exc
    except YFRateLimitError as exc:
        raise HTTPException(
            status_code=429,
            detail="Yahoo Finance rate-limited this request. Please retry later.",
        ) from exc
    except YFException as exc:
        raise HTTPException(status_code=502, detail=f"yfinance error: {exc}") from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - never leak a raw 500 for upstream data issues
        raise HTTPException(status_code=502, detail=f"Upstream data error: {exc}") from exc


# --------------------------------------------------------------------------
# Cache access: one wrapper for both choke points, one trace per request
# --------------------------------------------------------------------------
class CacheTrace:
    """The cache outcomes (HIT / MISS / STALE) of every upstream lookup a
    request made, reduced to one `X-Cache` value: STALE if anything stale
    was served (the data may be old - the signal that matters), else MISS
    if anything was fetched live, else HIT. None if nothing was looked up.
    BYPASS when the cache is disabled (MWL_CACHE_ENABLED=0)."""

    def __init__(self):
        self.outcomes: List[str] = []

    @property
    def header(self) -> Optional[str]:
        if not self.outcomes:
            return None
        if "BYPASS" in self.outcomes:
            return "BYPASS"
        if "STALE" in self.outcomes:
            return "STALE"
        if "MISS" in self.outcomes:
            return "MISS"
        return "HIT"

    def apply(self, response) -> None:
        if self.header is not None:
            response.headers["X-Cache"] = self.header


_trace_var: "ContextVar[Optional[CacheTrace]]" = ContextVar("cache_trace", default=None)


@contextmanager
def cache_trace() -> Iterator[CacheTrace]:
    """Collect the cache outcomes of every lookup made inside the block
    (in this thread), so a route can set `X-Cache` for the whole request
    - including composite ones such as the watchlist view."""
    trace = CacheTrace()
    token = _trace_var.set(trace)
    try:
        yield trace
    finally:
        _trace_var.reset(token)


def _record(outcome: str) -> None:
    if outcome != "BYPASS":
        _cache.record(outcome)
    trace = _trace_var.get()
    if trace is not None:
        trace.outcomes.append(outcome)


def _cached(
    key: str,
    ttl_for: Optional[Callable[[Any], float]],
    fetch_fn: Callable[[], Any],
    *,
    lock: Optional[str] = None,
    store: Optional[Callable[[Any], Dict[str, Tuple[Any, float]]]] = None,
) -> Any:
    """Serve `key` from the cache, or run `fetch_fn` through `_upstream`
    and store its result for `ttl_for(result)` seconds.

    * Fresh entry -> HIT, no call.
    * Otherwise the per-key single-flight lock is taken and the cache
      re-checked (another thread may have just filled it), then the live
      call is made -> MISS.
    * If the live call fails with 429 (local budget or Yahoo's limiter)
      or 502 and an expired entry is still within its stale allowance,
      that entry is served -> STALE. Any other failure, or no entry,
      propagates as today.

    One fetch feeding several entries (`.info` -> info + insights):
    `store` maps the fetched result to `{key: (value, ttl)}` for every
    entry it feeds - all are written, and `key`'s value is returned
    (`ttl_for` is then unused) - and `lock` names the single-flight lock
    the entries share (default: `key`), so concurrent misses on any of
    them make one call.

    Cached values are shared between requests: callers must not mutate
    them (the frames are only ever sliced and aggregated into new ones).

    With the cache disabled (MWL_CACHE_ENABLED=0) this is just
    `_upstream(fetch_fn)`, reported as BYPASS."""

    def entries_for(result: Any) -> Dict[str, Tuple[Any, float]]:
        return store(result) if store is not None else {key: (result, ttl_for(result))}

    if not CACHE_ENABLED:
        value = entries_for(_upstream(fetch_fn))[key][0]
        _record("BYPASS")
        return value
    entry = _cache.get_fresh(key)
    if entry is not None:
        _record("HIT")
        return entry.value
    with _cache.single_flight(lock or key):
        entry = _cache.lookup(key)
        if entry is not None and entry.is_fresh(_cache._now()):
            _record("HIT")
            return entry.value
        try:
            result = _upstream(fetch_fn)
        except HTTPException as exc:
            if exc.status_code in (429, 502) and entry is not None:
                _record("STALE")
                return entry.value
            raise
        entries = entries_for(result)
        for entry_key, (value, ttl) in entries.items():
            _cache.set(entry_key, value, ttl)
        _record("MISS")
        return entries[key][0]


def _known_alias(ticker: str) -> Optional[str]:
    """The dashed form Yahoo answered for `ticker` earlier (BRK.B -> BRK-B),
    if learned; fresh entries only - an alias is re-learned after expiry."""
    entry = _cache.get_fresh(_key(ticker, KIND_ALIAS))
    return entry.value if entry is not None else None


def _remember_alias(ticker: str, yahoo_symbol: str) -> None:
    if CACHE_ENABLED:
        _cache.set(_key(ticker, KIND_ALIAS), yahoo_symbol, CLOSED_WINDOW_TTL_SECONDS)


def cache_stats() -> dict:
    """Outcome counters plus each tier's details (`l1`: memory entries and
    bound, `l2`: SQLite path, entries, bytes and bound, or why it is off);
    used by /status."""
    return {"enabled": CACHE_ENABLED, **_cache.stats()}


def clear_cache() -> dict:
    """Drop every cached snapshot, insights entry, window and alias from
    both tiers (tests, operations); returns what each tier held."""
    return _cache.clear()


def symbol_cache_view(symbol: str) -> dict:
    """What the cache holds for one symbol (upper-cased), for
    `/status/{symbol}`: the `info` entry (and its `source`: `info` for a
    `.info` fetch, `sector-screener` when seeded by a top-performers
    fetch), the `insights` entry, the learned alias and every chart
    window, each with its state (`fresh`, or
    `stale` = expired but still servable if Yahoo fails; entries beyond
    the stale allowance are left out), clock, TTL and the tier(s) holding
    it. Read-only: makes no upstream call and changes nothing in the
    cache (no LRU recency, no promotion, no counters).

    Keys are matched by their exact kind, so only this symbol's entries
    are listed - `AA` never shows `AA:PL`'s or `BRK`'s `BRK.B`'s. Keys
    follow the symbol as requested: `BRK.B` and `BRK-B` are separate."""
    symbol = symbol.upper()
    view: dict = {
        "symbol": symbol,
        "cacheEnabled": CACHE_ENABLED,
        KIND_INFO: None,
        KIND_INSIGHTS: None,
        KIND_ALIAS: None,
        "charts": [],
    }
    if not CACHE_ENABLED:
        return view
    now = _cache._now()
    prefix = f"{symbol}:"
    for key, (entry, tiers) in _cache.peek_prefix(prefix).items():
        kind, _, rest = key[len(prefix):].partition(":")
        described = {
            "state": "fresh" if entry.is_fresh(now) else "stale",
            "storedAt": _iso_utc(entry.stored_at),
            "expiresAt": _iso_utc(entry.expires_at),
            "ageSeconds": max(0, int(entry.age(now))),
            "ttlSeconds": round(entry.expires_at - entry.stored_at),
            "tiers": tiers,
        }
        if kind == KIND_INFO and not rest:
            # `source`: a `.info` fetch, or seeded by a sector screener fetch
            source = entry.value.get(INFO_SOURCE, SOURCE_INFO) if isinstance(entry.value, dict) else SOURCE_INFO
            view[kind] = {"unknownSymbol": entry.value is None, "source": source, **described}
        elif kind == KIND_INSIGHTS and not rest:
            view[kind] = {"unknownSymbol": entry.value is None, **described}
        elif kind == KIND_ALIAS and not rest:
            view[KIND_ALIAS] = {"yahooSymbol": entry.value, **described}
        elif kind == KIND_CHART and rest.count(":") == 2:
            interval, first_day, day_after = rest.split(":")
            bars = len(entry.value) if entry.value is not None else 0
            view["charts"].append(
                {"interval": interval, "firstDay": first_day, "dayAfter": day_after, "bars": bars, **described}
            )
    view["charts"].sort(key=lambda c: (c["interval"], c["firstDay"], c["dayAfter"]))
    return view


def _fetch_window(ticker: str, first_day: date, day_after_last: date, interval: str) -> pd.DataFrame:
    """One chart call for an explicit date window, charged to the limiter.
    yfinance treats naive dates as midnight in the exchange's time zone,
    `start` inclusive and `end` exclusive, so the call returns exactly the
    calendar days [first_day, day_after_last).

    Dotted symbols: Yahoo uses dots for exchange suffixes (SAP.DE, 0700.HK,
    BARC.L) - those work as-is - but expects a DASH for US share classes
    (BRK-B), which most people type with a dot (BRK.B). If a dotted symbol
    returns nothing, retry once with dots replaced by dashes; the retry is
    a second, separately charged upstream call. A successful retry is
    remembered (`{ticker}:alias`) so later windows and snapshots for the
    same symbol go straight to the dashed form."""
    return _fetch_chart(ticker, start=first_day, end=day_after_last, interval=interval)


def _fetch_chart(ticker: str, **history_kwargs) -> pd.DataFrame:
    """One `Ticker.history(...)` call plus the dotted->dashed retry. The
    returned frame carries the symbol that produced it in
    `df.attrs[YAHOO_SYMBOL_ATTR]`."""
    alias = _known_alias(ticker)
    if alias is not None:
        df = _history_or_missing(alias, history_kwargs)
        if df is not None and not df.empty:
            df.attrs[YAHOO_SYMBOL_ATTR] = alias
            return df
        df = _empty_chart()
        df.attrs[YAHOO_SYMBOL_ATTR] = ticker
        return df
    df = _history_or_missing(ticker, history_kwargs)
    if df is None or df.empty:
        if "." in ticker:
            dashed = ticker.replace(".", "-")
            df = _history_or_missing(dashed, history_kwargs)
            if df is not None and not df.empty:
                _remember_alias(ticker, dashed)
                df.attrs[YAHOO_SYMBOL_ATTR] = dashed
                return df
        df = _empty_chart()
    df.attrs[YAHOO_SYMBOL_ATTR] = ticker
    return df


def _history_or_missing(symbol: str, history_kwargs: dict) -> Optional[pd.DataFrame]:
    """Charged `history()` call. Returns None when yfinance reports the
    symbol as unknown by RAISING rather than by returning an empty frame
    (it does that when `yf.config.debug.hide_exceptions` is False), so
    callers treat both signals the same way. Anything else propagates."""
    _limiter.try_acquire()
    try:
        return yf.Ticker(symbol).history(auto_adjust=True, **history_kwargs)
    except YFTickerMissingError:
        return None


def _empty_chart() -> pd.DataFrame:
    return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])


def _yahoo_symbol(df: pd.DataFrame, ticker: str) -> str:
    """The symbol Yahoo answered for (dash form for US share classes)."""
    return df.attrs.get(YAHOO_SYMBOL_ATTR, ticker)


# --------------------------------------------------------------------------
# Window resolution (shared by both endpoints)
# --------------------------------------------------------------------------
class Window(NamedTuple):
    """Exchange-local calendar dates the served bars span, both inclusive.
    For session-counted periods `start` is the first session's date; for
    calendar periods it is `end - (N - 1)` whether or not it traded."""

    start: date
    end: date  # D': the last trading day on or before the reference date

    def as_json(self) -> dict:
        return {"start": self.start.isoformat(), "end": self.end.isoformat()}


class Loaded(NamedTuple):
    """The bars of one resolved window plus what the response reports."""

    df: pd.DataFrame  # empty if nothing traded on or before the reference date
    window: Optional[Window]
    reference_date: date  # what was asked, or the exchange-local today
    symbol: str  # the symbol Yahoo answered for


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


def _today_local(tz) -> date:
    """Today's calendar date in the exchange's time zone."""
    return pd.Timestamp.now(tz=tz).date()


def _local_dates(df: pd.DataFrame) -> np.ndarray:
    """Exchange-local calendar date of every bar (the index is tz-aware in
    the exchange's zone, as yfinance returns it)."""
    return np.array(df.index.date, dtype=object)


def _resolve_window(df: pd.DataFrame, period: Period, reference_date: date):
    """Apply the window rule to a frame fetched with enough look-back:
    D' = last bar date on or before `reference_date`, then the period's
    sessions or calendar days ending on D'. Returns (bars, Window), or
    (empty frame, None) if nothing traded on or before the date."""
    if df.empty:
        return df, None
    dates = _local_dates(df)
    on_or_before = dates[dates <= reference_date]
    if len(on_or_before) == 0:
        return _empty_chart(), None
    end = on_or_before.max()
    if period in _SESSIONS:
        sessions = sorted(set(on_or_before))[-_SESSIONS[period] :]
        start = sessions[0]
    else:
        start = end - timedelta(days=_CALENDAR_DAYS[period] - 1)
    return df[(dates >= start) & (dates <= end)], Window(start, end)


def _load_window(
    ticker: str, period: Period, reference_date: Optional[date], interval: str, retention_days: Optional[int]
) -> Loaded:
    """The bars of `period`'s window ending on the last session on or
    before `reference_date` (None = today): one upstream call, or the
    cached result of the same call. The call covers the nominal span plus
    the resolution look-back, clamped to Yahoo's retention for the bar
    size; D' and the exact window are then taken from the bars themselves.

    The cache key is the exact call (`{ticker}:chart:{interval}:{first}:
    {day_after}`), so a repeated request is free within the TTL. A window
    ending before today (UTC) is closed - every exchange's session on that
    date is over - and keeps for CLOSED_WINDOW_TTL_SECONDS; one that
    reaches today (the rolling window, or `referenceDate` = today) for
    OPEN_WINDOW_TTL_SECONDS; an empty result (unknown symbol, or a date
    before the listing) for NEGATIVE_TTL_SECONDS."""
    today = _today_utc()
    # Rolling: "today" in the exchange's zone is not known before the call
    # (exchanges east of UTC are on tomorrow for part of every UTC day), so
    # ask up to UTC tomorrow and take the newest bar as D'.
    asked = reference_date if reference_date is not None else today + timedelta(days=1)
    first_day = asked - timedelta(days=_NOMINAL_SPAN_DAYS[period] - 1 + RESOLUTION_LOOKBACK_DAYS)
    if retention_days is not None:
        first_day = max(first_day, today - timedelta(days=retention_days))
    day_after = asked + timedelta(days=1)
    closed = asked < today

    def ttl_for(frame: pd.DataFrame) -> float:
        if frame.empty:
            return NEGATIVE_TTL_SECONDS
        return CLOSED_WINDOW_TTL_SECONDS if closed else OPEN_WINDOW_TTL_SECONDS

    df = _cached(
        _key(ticker, KIND_CHART, interval, first_day.isoformat(), day_after.isoformat()),
        ttl_for,
        lambda: _fetch_window(ticker, first_day, day_after, interval),
    )
    bars, window = _resolve_window(df, period, asked)
    if reference_date is None:
        reference_date = _today_local(df.index.tz) if not df.empty else today
    return Loaded(bars, window, reference_date, _yahoo_symbol(df, ticker))


# --------------------------------------------------------------------------
# referenceDate parsing and validation (before any upstream call)
# --------------------------------------------------------------------------
def _parse_reference_dates(raw: str) -> List[date]:
    """Parse the `referenceDate` query value: 1..MAX_REFERENCE_DATES
    comma-separated YYYY-MM-DD dates, whitespace tolerated, no duplicates.
    Every problem is a 422 naming the offending item, raised before any
    upstream call is made."""
    items = [item.strip() for item in raw.split(",")]
    if len(items) > MAX_REFERENCE_DATES:
        raise HTTPException(
            status_code=422,
            detail=f"referenceDate accepts at most {MAX_REFERENCE_DATES} dates, got {len(items)}.",
        )
    dates: List[date] = []
    for item in items:
        if not item:
            raise HTTPException(
                status_code=422,
                detail="referenceDate contains an empty item; expected comma-separated YYYY-MM-DD dates.",
            )
        if not _ISO_DATE.match(item):
            raise HTTPException(status_code=422, detail=f"referenceDate '{item}' is not a valid YYYY-MM-DD date.")
        try:
            parsed = date.fromisoformat(item)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"referenceDate '{item}' is not a valid calendar date.")
        if parsed in dates:
            raise HTTPException(status_code=422, detail=f"referenceDate contains '{item}' more than once.")
        dates.append(parsed)
    return dates


class Retention(NamedTuple):
    """How far back Yahoo keeps the bars a period needs, for the 422 message."""

    days: int
    bars: str  # e.g. "hourly"
    alternative: str  # e.g. "a daily period (WEEK, MONTH...)"


def _validate_reference_date(reference_date: date, period: Period, retention: Optional[Retention]) -> None:
    """Reject windows that can never have data BEFORE spending upstream
    budget: future dates, and windows whose nominal span starts before
    Yahoo's retention of the bars the period needs (`retention` is None
    for daily bars, which go back decades)."""
    today = _today_utc()
    # Exchanges east of UTC are already on "tomorrow" for part of every UTC
    # day, so their current local date must still be accepted: allow one
    # day of slack (no exchange is more than 14h ahead of UTC).
    if reference_date > today + timedelta(days=1):
        raise HTTPException(
            status_code=422,
            detail=f"referenceDate {reference_date.isoformat()} is in the future (today is {today.isoformat()} UTC).",
        )
    if retention is None:
        return
    nominal_start = reference_date - timedelta(days=_NOMINAL_SPAN_DAYS[period] - 1)
    if nominal_start < today - timedelta(days=retention.days):
        raise HTTPException(
            status_code=422,
            detail=(
                f"referenceDate {reference_date.isoformat()} is too old for period {period.value}: Yahoo Finance "
                f"keeps {retention.bars} bars for ~{retention.days} days only. Use a more recent referenceDate or "
                f"{retention.alternative}."
            ),
        )


# --------------------------------------------------------------------------
# Request flow
# --------------------------------------------------------------------------
class Bars(NamedTuple):
    """How a period is served: the bar size fetched, the record granularity
    label reported, and the retention of that bar size (None: daily bars,
    which go back decades)."""

    interval: str
    label: str
    retention: Optional[Retention]

    @property
    def intraday(self) -> bool:
        return self.interval != DAILY_INTERVAL


def _serve(ticker: str, period: Period, reference_date: Optional[str], bars: Bars, render) -> dict:
    """Validate every reference date first, load one window per date,
    render each (None = nothing usable), 404 only if nothing at all was
    served. Without `referenceDate` the single window ending today is
    returned flat; with it the response is keyed by date."""
    ticker = ticker.upper()
    header = {"ticker": ticker, "symbol": ticker, "period": period.value, "interval": bars.label}
    retention_days = bars.retention.days if bars.retention else None

    if reference_date is None:
        loaded = _load_window(ticker, period, None, bars.interval, retention_days)
        body = render(loaded.df, bars.intraday) if loaded.window is not None else None
        if body is None:
            raise HTTPException(status_code=404, detail=f"No price data found for {ticker} over period {period.value}.")
        header["symbol"] = loaded.symbol
        return {**header, "referenceDate": loaded.reference_date.isoformat(), "window": loaded.window.as_json(), **body}

    dates = _parse_reference_dates(reference_date)
    for d in dates:
        _validate_reference_date(d, period, bars.retention)

    results = {}
    for d in dates:
        loaded = _load_window(ticker, period, d, bars.interval, retention_days)
        body = render(loaded.df, bars.intraday) if loaded.window is not None else None
        if body is not None:
            header["symbol"] = loaded.symbol
        results[d.isoformat()] = None if body is None else {"window": loaded.window.as_json(), **body}
    if all(r is None for r in results.values()):
        listed = ", ".join(d.isoformat() for d in dates)
        raise HTTPException(
            status_code=404,
            detail=f"No price data found for {ticker} over period {period.value} ending on {listed}.",
        )
    return {**header, "results": results}


_REFERENCE_DATE_QUERY = Query(
    None,
    alias="referenceDate",
    description=(
        "Optional end date(s) of the window, YYYY-MM-DD: one date (2026-10-23) or up to "
        f"{MAX_REFERENCE_DATES} unique dates separated by commas (2026-10-23,2026-10-16). The window ends on the "
        "last trading day on or before each date instead of today, and the response is keyed by date. Dates must "
        "not be in the future; periods served from intraday bars must be within Yahoo's retention (see the "
        "endpoint description)."
    ),
)


# --------------------------------------------------------------------------
# Downsampling / serialisation helpers
# --------------------------------------------------------------------------
_OHLC_COLUMNS = ["Open", "High", "Low", "Close"]


def _aggregate_bins(df: pd.DataFrame, bin_ids: np.ndarray) -> pd.DataFrame:
    """One OHLC bar per bin: first Open, max High, min Low, last Close,
    stamped with the last bar of the bin (so the record's datetime is the
    last trading day in it). NaNs are skipped within a bin."""
    groups = df.groupby(bin_ids, sort=False)
    out = groups[_OHLC_COLUMNS].agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"})
    out.index = pd.DatetimeIndex([df.index[groups.indices[key][-1]] for key in out.index], name=df.index.name)
    return out.sort_index()


def _fortnightly(df: pd.DataFrame, bin_days: int = 14) -> pd.DataFrame:
    """One record per `bin_days`-wide bin, bins anchored at the newest bar
    so the latest record always ends on the window's last close."""
    if df.empty:
        return df
    # age in exchange-local calendar days (timestamp arithmetic would be
    # off by one across a DST change: local midnights are 23/25h apart)
    dates = _local_dates(df)
    age_days = np.array([(dates[-1] - d).days for d in dates])
    return _aggregate_bins(df, age_days // bin_days)


def _monthly(df: pd.DataFrame) -> pd.DataFrame:
    """One record per calendar month (the current month's is partial)."""
    if df.empty:
        return df
    return _aggregate_bins(df, df.index.strftime("%Y-%m").to_numpy())


def _number(value) -> Optional[float]:
    return None if pd.isna(value) else round(float(value), 4)


def _to_records(df: pd.DataFrame, intraday: bool) -> List[dict]:
    """[{datetime, open, high, low, close}] per bar. Intraday bars carry a
    real time -> full ISO-8601 with exchange UTC offset; daily-or-coarser
    bars only know the date -> YYYY-MM-DD. Bars without a Close are
    skipped; a missing Open/High/Low is null."""
    records = []
    for ts, row in df[_OHLC_COLUMNS].iterrows():
        if pd.isna(row["Close"]):
            continue
        records.append(
            {
                "datetime": ts.isoformat() if intraday else ts.date().isoformat(),
                "open": _number(row["Open"]),
                "high": _number(row["High"]),
                "low": _number(row["Low"]),
                "close": _number(row["Close"]),
            }
        )
    return records


# ==========================================================================
# .info: one fetch, several cache entries ("kinds") with their own TTLs
# ==========================================================================
# A symbol is "known" when `.info` carries any of these; otherwise Yahoo
# has no such symbol and every endpoint reading `.info` answers 404.
_SNAPSHOT_REQUIRED_ANY = ("regularMarketPrice", "currentPrice", "longName", "shortName")

# The `.info` keys `_build_snapshot` reads.
_SNAPSHOT_INFO_FIELDS = (
    "regularMarketPrice",
    "currentPrice",
    "previousClose",
    "sector",
    "currency",
    "symbol",
    "language",
    "longName",
    "shortName",
    "exchange",
    "market",
    "displayName",
)

# The `.info` keys `_build_insights` reads, grouped as the response groups
# them. The figures come from Yahoo's `financialData` quoteSummary module,
# which `.info` already requests - so insights cost no extra upstream call.
# `symbol` / `currency` are kept in the insights entry too, so it can be
# served on its own after the (shorter-lived) snapshot entry has expired.
_RECOMMENDATION_FIELDS = ("recommendationKey", "recommendationMean", "numberOfAnalystOpinions")
_PRICE_TARGET_FIELDS = ("targetHighPrice", "targetLowPrice", "targetMeanPrice", "targetMedianPrice")
_FINANCIAL_HEALTH_FIELDS = ("totalCash", "totalDebt", "revenueGrowth", "profitMargins")
_INSIGHTS_INFO_FIELDS = (
    "symbol",
    "currency",
    "financialCurrency",
    *_RECOMMENDATION_FIELDS,
    *_PRICE_TARGET_FIELDS,
    *_FINANCIAL_HEALTH_FIELDS,
)

# Every value derived from `.info` records when Yahoo was asked, under this
# key (epoch seconds, the cache's clock): the insights' `asOf` / `Age`.
FETCHED_AT = "fetchedAt"
# Where a `{SYMBOL}:info` entry came from, for `/status/{symbol}`: absent =
# a `.info` fetch; SOURCE_SCREENER = seeded from a sector's top-performers
# screener result (`_seed_snapshots`).
INFO_SOURCE = "source"
SOURCE_INFO = "info"
SOURCE_SCREENER = "sector-screener"


class InfoKind(NamedTuple):
    """One cache entry derived from `.info`: the keys it keeps and its TTL
    (a function, so the module setting is read at call time)."""

    fields: Tuple[str, ...]
    ttl: Callable[[], float]


# Every `.info` fetch writes ALL of these entries (`{SYMBOL}:{kind}`),
# whichever one the request needed: the fetch is paid anyway, and this
# keeps every kind as fresh as the most recent fetch. A new kind derived
# from `.info` is one more line here (plus its builder and route).
_INFO_KINDS = {
    KIND_INFO: InfoKind(_SNAPSHOT_INFO_FIELDS, lambda: SNAPSHOT_TTL_SECONDS),
    KIND_INSIGHTS: InfoKind(_INSIGHTS_INFO_FIELDS, lambda: INSIGHTS_TTL_SECONDS),
}

# What a fetch keeps of `.info`: only the keys some kind reads. The full
# `.info` is ~150 keys (company officers, a long business summary...) that
# would only inflate both cache tiers. A builder reading a key that is not
# in its kind's fields silently gets None - add it there.
_INFO_FIELDS = tuple(dict.fromkeys(field for kind in _INFO_KINDS.values() for field in kind.fields))


def _fetch_info(ticker: str, kind: str) -> Optional[dict]:
    """The cached `.info` entry `kind` (KIND_INFO / KIND_INSIGHTS) for
    `ticker` (upper-cased): a dict with that kind's fields (None where
    Yahoo has no value) plus FETCHED_AT, or None when Yahoo knows no such
    symbol.

    This is the one `.info` choke point. On a miss of ANY kind it makes
    one fetch (2 calls, 4 with the dash retry) and writes EVERY kind,
    each with its own TTL (`_INFO_KINDS`) - or, for an unknown symbol,
    None into every kind for NEGATIVE_TTL_SECONDS. So the snapshot, the
    watchlist view and the insights share fetches: `/stock/AAPL/insights`
    right after `/stock/AAPL` is a HIT, and each snapshot refresh renews
    the insights. The kinds share one single-flight lock per symbol, so
    concurrent misses across endpoints make one call. Failures map to
    HTTPException 429 (budget / Yahoo limiter) or 502 (anything else) -
    unless this kind's entry can be served stale instead.

    The `info` entry has a second writer: a sector's top-performers
    screener fetch seeds it for the stocks it ranks (`_seed_snapshots`),
    leaving `insights` alone. Reading is the same either way."""

    def fetch_info(symbol: str):
        # yfinance .info issues two HTTP requests (quoteSummary + v7 quote).
        _limiter.try_acquire()
        _limiter.try_acquire()
        return yf.Ticker(symbol).info or {}

    def usable(info: dict) -> bool:
        return any(info.get(k) is not None for k in _SNAPSHOT_REQUIRED_ANY)

    def fetch():
        alias = _known_alias(ticker)
        if alias is not None:
            info = fetch_info(alias)
        else:
            info = fetch_info(ticker)
            if not usable(info) and "." in ticker:
                # Yahoo expects US share classes dashed (BRK.B -> BRK-B).
                dashed = ticker.replace(".", "-")
                info = fetch_info(dashed)
                if usable(info):
                    _remember_alias(ticker, dashed)
        if not usable(info):
            return None
        return {key: info.get(key) for key in _INFO_FIELDS}

    def store(projection: Optional[dict]) -> Dict[str, Tuple[Any, float]]:
        fetched_at = _cache._now()
        entries = {}
        for name, spec in _INFO_KINDS.items():
            if projection is None:
                entries[_key(ticker, name)] = (None, NEGATIVE_TTL_SECONDS)
            else:
                value = {field: projection.get(field) for field in spec.fields}
                value[FETCHED_AT] = fetched_at
                entries[_key(ticker, name)] = (value, spec.ttl())
        return entries

    return _cached(_key(ticker, kind), None, fetch, lock=_key(ticker, "fetch", "info"), store=store)


def _iso_utc(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age_seconds(epoch_seconds: float) -> int:
    return max(0, int(_cache._now() - epoch_seconds))


# ==========================================================================
# GET /stock/{symbol}
# ==========================================================================
def _build_snapshot(ticker: str, info: dict) -> dict:
    price = info.get("regularMarketPrice")
    if price is None:
        price = info.get("currentPrice")
    if price is None:
        price = info.get("previousClose")
    return {
        "ticker": ticker,
        "sector": info.get("sector"),
        "fulldayPrice": price,
        "currency": info.get("currency"),
        "symbol": info.get("symbol") or ticker,
        "language": info.get("language"),
        "longName": info.get("longName") or info.get("shortName"),
        "exchange": info.get("exchange"),
        "market": info.get("market"),
        "displayName": info.get("displayName") or info.get("shortName"),
    }


@router.get("/{ticker}")
def get_stock_snapshot(ticker: str, response: Response):
    """Current snapshot of a symbol.

    Response::

        {
          "ticker": "AAPL",
          "sector": "Technology",
          "fulldayPrice": 347.725,
          "currency": "USD",
          "symbol": "AAPL",
          "language": "en-US",
          "longName": "Apple Inc.",
          "exchange": "NMS",
          "market": "us_market",
          "displayName": "Apple"
        }

    * `fulldayPrice` is Yahoo's `regularMarketPrice` (the live price during
      the session, the official close after it), falling back to
      `currentPrice` then `previousClose`.
    * `sector` comes from Yahoo's company profile; it is null for ETFs,
      indices and funds. `displayName` falls back to `shortName`.
    * Upstream cost: 2 requests per call (yfinance `.info` = quoteSummary
      + quote); 4 if a dotted symbol has to be retried in dash form -
      unless the snapshot fields are cached (`{SYMBOL}:info`, fresh for
      SNAPSHOT_TTL_SECONDS), in which case none. `X-Cache` says which
      (HIT / MISS / STALE). A fetch made here refreshes the insights too.
    """
    with cache_trace() as trace:
        snapshot = fetch_snapshot(ticker)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"Ticker {ticker.upper()} not found.")
    trace.apply(response)
    return snapshot


def fetch_snapshot(ticker: str) -> Optional[dict]:
    """The `/stock/{symbol}` snapshot for `ticker` (upper-cased), or None
    when Yahoo knows no such symbol. Shared by the snapshot endpoint and
    the watchlist view; built from the cached `{SYMBOL}:info` entry
    (`_fetch_info`), so it pays - and fails - exactly as that does."""
    ticker = ticker.upper()
    info = _fetch_info(ticker, KIND_INFO)
    return None if info is None else _build_snapshot(ticker, info)


# ==========================================================================
# GET /stock/{symbol}/insights
# ==========================================================================
# Yahoo's `recommendationKey` for a symbol no analyst covers.
_NO_RECOMMENDATION = "none"


def _value(raw) -> Any:
    """A `.info` value as served: as-is (no rounding - Yahoo's integers,
    such as `totalCash`, stay integers), but NaN -> None, because `.info`
    can carry NaN where it has no figure and NaN is not valid JSON."""
    if isinstance(raw, float) and np.isnan(raw):
        return None
    return raw


def _build_insights(ticker: str, info: dict) -> dict:
    """Group the fields of a `{SYMBOL}:insights` entry. Every field is
    nullable on its own: an ETF has none of them, a stock without analyst
    coverage still has its financial figures. `asOf` is when Yahoo was
    asked (the same on every HIT of the entry, older on a STALE one)."""
    recommendation = {key: _value(info.get(key)) for key in _RECOMMENDATION_FIELDS}
    key = recommendation["recommendationKey"]
    if isinstance(key, str) and key.strip().lower() == _NO_RECOMMENDATION:
        recommendation["recommendationKey"] = None
    return {
        "ticker": ticker,
        "symbol": info.get("symbol") or ticker,
        "asOf": _iso_utc(info[FETCHED_AT]),
        "currency": _value(info.get("currency")),
        "financialCurrency": _value(info.get("financialCurrency")),
        "recommendation": recommendation,
        "priceTarget": {key: _value(info.get(key)) for key in _PRICE_TARGET_FIELDS},
        "financialHealth": {key: _value(info.get(key)) for key in _FINANCIAL_HEALTH_FIELDS},
    }


@router.get("/{ticker}/insights")
def get_stock_insights(ticker: str, response: Response):
    """Analyst consensus, price targets and financial health of a symbol.

    Response::

        {
          "ticker": "AAPL",
          "symbol": "AAPL",
          "asOf": "2026-10-21T18:03:12Z",
          "currency": "USD",
          "financialCurrency": "USD",
          "recommendation": {"recommendationKey": "buy", "recommendationMean": 1.9,
                             "numberOfAnalystOpinions": 38},
          "priceTarget": {"targetHighPrice": 300.0, "targetLowPrice": 200.0,
                          "targetMeanPrice": 255.5, "targetMedianPrice": 250.0},
          "financialHealth": {"totalCash": 61550000256, "totalDebt": 105234000128,
                              "revenueGrowth": 0.061, "profitMargins": 0.263}
        }

    * Field names and values are Yahoo's (yfinance `.info`), passed
      through unrounded. `recommendationKey` is e.g. `strong_buy`, `buy`,
      `hold`, `underperform`, `sell`; `recommendationMean` runs from 1
      (strong buy) to 5 (sell). `revenueGrowth` and `profitMargins` are
      fractions (0.061 = 6.1%).
    * `currency` is the trading currency (that of the price targets);
      `financialCurrency` the reporting currency of `totalCash` and
      `totalDebt` - they differ e.g. for foreign companies listed in the US.
    * Every field is null when Yahoo has no figure for it: all of them for
      ETFs, indices and funds; `recommendation` and `priceTarget` for
      stocks without analyst coverage (Yahoo's `recommendationKey: "none"`
      is served as null). 404 only for an unknown symbol.
    * `ticker` echoes the request; `symbol` is the symbol Yahoo answered
      for (BRK.B -> BRK-B, as for the snapshot).
    * Data age: `asOf` (UTC) is when the figures were fetched from Yahoo;
      the `Age` header says the same in seconds.
    * Caching and cost: cached as `{SYMBOL}:insights` for
      INSIGHTS_TTL_SECONDS (default 24 h), and rewritten by every `.info`
      fetch - including each snapshot / watchlist refresh of the symbol,
      which are therefore never older than the snapshot's 5 minutes. A
      miss fetches `.info` (2 requests, 4 with the dash retry) and
      refreshes the snapshot entry too. `X-Cache` says HIT / MISS / STALE.
      Not investment advice: Yahoo's data, served as-is.
    """
    ticker = ticker.upper()
    with cache_trace() as trace:
        info = _fetch_info(ticker, KIND_INSIGHTS)
    if info is None:
        raise HTTPException(status_code=404, detail=f"Ticker {ticker} not found.")
    trace.apply(response)
    response.headers["Age"] = str(_age_seconds(info[FETCHED_AT]))
    return _build_insights(ticker, info)


def fetch_insights(ticker: str) -> Optional[dict]:
    """The `/stock/{symbol}/insights` body for `ticker` (upper-cased), or
    None when Yahoo knows no such symbol; built from the cached
    `{SYMBOL}:insights` entry (`_fetch_info`)."""
    ticker = ticker.upper()
    info = _fetch_info(ticker, KIND_INSIGHTS)
    return None if info is None else _build_insights(ticker, info)


# ==========================================================================
# A sector's top performers (Yahoo's equity screener), for
# GET /sector/{sector}/top-performers (sector_router.py)
# ==========================================================================
class _LowerCaseChoice(str, Enum):
    """A lower-case query value accepted case-insensitively and trimmed
    (`Last-Year`, ` MID `); anything else is a 422 from FastAPI."""

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            normalised = value.strip().lower()
            for member in cls:
                if member.value == normalised:
                    return member
        return None


class PerformancePeriod(_LowerCaseChoice):
    """What the ranking measures: today's session change, or the change
    over the last 52 weeks - the two returns Yahoo's equity screener can
    sort on (it has no week or month return)."""

    TODAY = "today"
    LAST_YEAR = "last-year"


class MarketCap(_LowerCaseChoice):
    """Which companies compete, by market capitalisation
    (`TOP_PERFORMERS_MARKET_CAPS`): three size bands, plus MID_LARGE = mid
    and large together, the universe the endpoint had before `market`
    existed - and still its default, so a request without `market` sends
    Yahoo the same query as before (asking for TOP_PERFORMERS_FETCH_SIZE
    rows instead of 20)."""

    SMALL = "small"
    MID = "mid"
    LARGE = "large"
    MID_LARGE = "mid-large"


class CapRange(NamedTuple):
    """A market-cap band in USD: `minimum` inclusive, `maximum` exclusive
    (None = no upper bound), so adjacent bands (small / mid / large) never
    share a stock."""

    minimum: int
    maximum: Optional[int]


class Ranking(NamedTuple):
    """How a period is ranked: the screener field Yahoo sorts on, and the
    served performer field that holds the same figure (re-sorted locally)."""

    sort_field: str
    performer_field: str


DEFAULT_PERFORMANCE_PERIOD = PerformancePeriod.TODAY
# The universe of the endpoint before `market` existed: not a breaking change.
DEFAULT_MARKET_CAP = MarketCap.MID_LARGE

# The conventional US size bands, plus mid + large together (>= $2B, the
# floor of Yahoo's own "day gainers" screen); "small_cap_gainers" uses < $2B.
# MID_LARGE overlaps MID and LARGE: it is a separate list (its own screener
# call and cache entry), not a merge of theirs.
TOP_PERFORMERS_MARKET_CAPS: Dict[MarketCap, CapRange] = {
    MarketCap.SMALL: CapRange(300_000_000, 2_000_000_000),
    MarketCap.MID: CapRange(2_000_000_000, 10_000_000_000),
    MarketCap.LARGE: CapRange(10_000_000_000, None),
    MarketCap.MID_LARGE: CapRange(2_000_000_000, None),
}
# Which stocks compete besides the sector and the size band: one region,
# and a price floor so that the list is not made of penny stocks (Yahoo's
# own "day gainers" threshold).
TOP_PERFORMERS_REGION = "us"
TOP_PERFORMERS_MIN_PRICE = 5
# Rows kept per sector: the most a request may ask for, so one upstream
# call serves every `limit`.
TOP_PERFORMERS_MAX = 20
# Rows asked of Yahoo per call (still one request; Yahoo allows 250). More
# than are kept, because Yahoo's screener filters on its own figures
# (`intradaymarketcap`, `intradayprice`), which for some stocks disagree
# with the quote we serve - e.g. a "small cap" (screener < $2B) whose
# quoted `marketCap` is $8.8B, typically a company with several share
# classes. Such rows are dropped (`_within_filters`) and the next best
# take their place.
TOP_PERFORMERS_FETCH_SIZE = 50
# period -> (screener sort field, performer field holding the same figure).
# `percentchange` is today's session change (latest price vs the previous
# close), carried by the quotes as `regularMarketChangePercent`;
# `fiftytwowkpercentchange` the change over 52 weeks, carried as
# `fiftyTwoWeekChangePercent` (both in percent: 8.7 = +8.7 %). The 52-week
# figure is Yahoo's own (one screener call), accepted over computing a
# dividend-adjusted return from each stock's history (one call per stock),
# so it may differ slightly from a YEAR window of /historic.
TOP_PERFORMERS_RANKINGS: Dict[PerformancePeriod, Ranking] = {
    PerformancePeriod.TODAY: Ranking("percentchange", "changePercent"),
    PerformancePeriod.LAST_YEAR: Ranking("fiftytwowkpercentchange", "fiftyTwoWeekChangePercent"),
}
# What each served performer is built from (the screener's quote keys).
_PERFORMER_FIELDS = {
    "price": "regularMarketPrice",
    "change": "regularMarketChange",
    "changePercent": "regularMarketChangePercent",
    "previousClose": "regularMarketPreviousClose",
    "fiftyTwoWeekChangePercent": "fiftyTwoWeekChangePercent",
    "marketCap": "marketCap",
    "volume": "regularMarketVolume",
    "currency": "currency",
    "exchange": "exchange",
    "marketState": "marketState",
}


class TopPerformers(NamedTuple):
    """A sector's cached top performers, plus how old they are."""

    performers: List[dict]  # best first, `rank` 1..n, n <= TOP_PERFORMERS_MAX
    as_of: str  # when Yahoo was asked (ISO-8601 UTC)
    next_refresh_at: str  # when the entry expires: the next clock hour (ISO-8601 UTC)
    age_seconds: int  # seconds since `as_of`


def _top_performers_key(sector_key: str, period: PerformancePeriod, market: MarketCap) -> str:
    # Lower-case "sector:" namespace: symbols are upper-cased, so no symbol's
    # `{SYMBOL}:` keys (or `/status/{symbol}` listing) can overlap it. The
    # period and the whole universe (region, cap band, price floor) are part
    # of the key, so changing any of them never serves old rows.
    caps = TOP_PERFORMERS_MARKET_CAPS[market]
    return ":".join(
        ("sector", sector_key, "top-performers", period.value, TOP_PERFORMERS_REGION,
         str(caps.minimum), str(caps.maximum) if caps.maximum is not None else "none",
         str(TOP_PERFORMERS_MIN_PRICE))
    )


def _top_performers_query(sector_name: str, market: MarketCap) -> "yf.EquityQuery":
    """The screener query for one sector and size band: sector (display
    name - the only spelling the screener accepts), region, market cap in
    [minimum, maximum), price >= TOP_PERFORMERS_MIN_PRICE."""
    caps = TOP_PERFORMERS_MARKET_CAPS[market]
    operands = [
        yf.EquityQuery("eq", ["sector", sector_name]),
        yf.EquityQuery("eq", ["region", TOP_PERFORMERS_REGION]),
        yf.EquityQuery("gte", ["intradaymarketcap", caps.minimum]),
    ]
    if caps.maximum is not None:
        operands.append(yf.EquityQuery("lt", ["intradaymarketcap", caps.maximum]))
    operands.append(yf.EquityQuery("gte", ["intradayprice", TOP_PERFORMERS_MIN_PRICE]))
    return yf.EquityQuery("and", operands)


def _next_refresh(epoch_seconds: float) -> float:
    """The first multiple of TOP_PERFORMERS_REFRESH_SECONDS (counted from
    the epoch - the top of the hour for 3600) after `epoch_seconds`."""
    interval = TOP_PERFORMERS_REFRESH_SECONDS
    return (epoch_seconds // interval + 1) * interval


def _is_number(raw) -> bool:
    return isinstance(raw, (int, float)) and not isinstance(raw, bool) and not np.isnan(raw)


def _performer(quote: dict) -> dict:
    """One screener quote as served: Yahoo's values unrounded, NaN -> null,
    `regularMarketTime` (epoch seconds) -> ISO-8601 UTC."""
    market_time = quote.get("regularMarketTime")
    return {
        "symbol": quote["symbol"],
        "name": _value(quote.get("longName")) or _value(quote.get("shortName")),
        **{field: _value(quote.get(source)) for field, source in _PERFORMER_FIELDS.items()},
        "marketTime": _iso_utc(market_time) if _is_number(market_time) else None,
    }


def _within_filters(performer: dict, caps: CapRange) -> bool:
    """Whether a performer's own served values agree with the filters the
    response shows: `marketCap` in [minimum, maximum), `price` >=
    TOP_PERFORMERS_MIN_PRICE. A missing value is not a contradiction -
    Yahoo's screener let the stock through."""
    cap, price = performer["marketCap"], performer["price"]
    if _is_number(cap) and (cap < caps.minimum or (caps.maximum is not None and cap >= caps.maximum)):
        return False
    return not (_is_number(price) and price < TOP_PERFORMERS_MIN_PRICE)


def _best_first(performer: dict, field: str):
    change = performer[field]
    return (0, -change) if _is_number(change) else (1, 0)


# The screener's quotes are Yahoo quote documents - what the v7-quote half
# of `.info` contributes to the snapshot (price, names, exchange, currency,
# language, market, displayName) - and the sector is the one screened. A
# quote missing any of these keys is NOT seeded, and its snapshot keeps
# coming from `.info`: a seeded snapshot never shows null where a fetched
# one would have a value. (`displayName` is optional: Yahoo omits it for
# many stocks in both sources, and the snapshot falls back to `shortName`.)
_SEED_REQUIRED = ("currency", "exchange", "language", "market")


def _seedable(quote: dict) -> bool:
    return (
        _is_number(quote.get("regularMarketPrice"))
        and all(isinstance(quote.get(field), str) and quote[field] for field in _SEED_REQUIRED)
        and bool(quote.get("longName") or quote.get("shortName"))
    )


def _seed_snapshots(quotes: List[dict], sector_name: str, fetched_at: float) -> int:
    """Write `{SYMBOL}:info` for each complete quote of a screener result,
    exactly as a `.info` fetch would (the snapshot fields, `fetchedAt`,
    SNAPSHOT_TTL_SECONDS), with `sector` = the sector screened and
    `source` = SOURCE_SCREENER. Returns how many were written.

    * Only the snapshot entry: `{SYMBOL}:insights` (analyst figures, which
      change at most daily) is left as it is, with its own TTL; `/insights`
      still makes its own `.info` fetch when that entry has expired.
    * Overwrites whatever `info` entry is there - the screener data is as
      new as any - including a remembered "unknown symbol".
    * Runs only when the screener is actually called, never on a cache
      hit of the top-performers entry (that would put older data back).
    * Not under the symbol's `.info` lock: a `.info` fetch finishing at the
      same moment simply writes after or before this, both fresh."""
    if not CACHE_ENABLED:
        return 0
    seeded = 0
    for quote in quotes:
        if not _seedable(quote):
            continue
        value = {field: quote.get(field) for field in _SNAPSHOT_INFO_FIELDS}
        value.update({"sector": sector_name, FETCHED_AT: fetched_at, INFO_SOURCE: SOURCE_SCREENER})
        _cache.set(_key(str(quote["symbol"]).upper(), KIND_INFO), value, SNAPSHOT_TTL_SECONDS)
        seeded += 1
    return seeded


def fetch_top_performers(
    sector_key: str,
    sector_name: str,
    period: PerformancePeriod = DEFAULT_PERFORMANCE_PERIOD,
    market: MarketCap = DEFAULT_MARKET_CAP,
) -> TopPerformers:
    """The TOP_PERFORMERS_MAX best stocks of one sector over `period`
    (today's session change, or the change over the last 52 weeks), among
    the companies of one size band (`market`), from one screener call:
    sector + TOP_PERFORMERS_REGION, market cap in the band's
    [minimum, maximum), price >= TOP_PERFORMERS_MIN_PRICE, sorted by the
    period's field (`TOP_PERFORMERS_RANKINGS`), descending. `sector_name`
    is the display name - the only spelling the screener accepts.

    Yahoo is asked for TOP_PERFORMERS_FETCH_SIZE rows; those whose own
    `marketCap` / `price` contradict the filters (Yahoo's screener uses
    its own figures, which can disagree with the quote) are dropped, and
    the best TOP_PERFORMERS_MAX of the rest are kept - so every served row
    agrees with the `filters` the response shows.

    The same fetch seeds the `/stock/{symbol}` snapshot of every stock it
    ranks (`_seed_snapshots`), so a snapshot asked for right after the
    list shows the same price and costs no call.

    Cached per (sector, period, market) as `sector:{key}:top-performers:...`
    until the next clock hour (TOP_PERFORMERS_REFRESH_SECONDS), whenever
    it was fetched: on-demand refresh on the clock, one call per sector,
    period and market per hour at most. Rows are re-sorted locally on the
    period's performer field (a null sorts last), so the ranking never
    depends on how Yahoo ordered them. When the best performers are all
    negative they are still the sector's best. 429 / 502 like every
    upstream call, served stale from an expired entry if there is one
    (within STALE_MAX_AGE_SECONDS)."""
    ranking = TOP_PERFORMERS_RANKINGS[period]
    caps = TOP_PERFORMERS_MARKET_CAPS[market]

    def fetch() -> dict:
        query = _top_performers_query(sector_name, market)
        _limiter.try_acquire()
        result = yf.screen(query, sortField=ranking.sort_field, sortAsc=False, size=TOP_PERFORMERS_FETCH_SIZE)
        quotes = result.get("quotes") if isinstance(result, dict) else None
        if not isinstance(quotes, list):
            raise ValueError(f"the screener answered without a quote list for sector {sector_name!r}")
        candidates = ((_performer(quote), quote) for quote in quotes if isinstance(quote, dict) and quote.get("symbol"))
        ranked = sorted(
            (pair for pair in candidates if _within_filters(pair[0], caps)),
            key=lambda pair: _best_first(pair[0], ranking.performer_field),
        )[:TOP_PERFORMERS_MAX]
        performers = [performer for performer, _ in ranked]
        fetched_at = _cache._now()
        _seed_snapshots([quote for _, quote in ranked], sector_name, fetched_at)
        return {
            "performers": [{"rank": rank, **p} for rank, p in enumerate(performers, start=1)],
            FETCHED_AT: fetched_at,
            "refreshAt": _next_refresh(fetched_at),
        }

    def ttl_for(entry: dict) -> float:
        return max(0.0, entry["refreshAt"] - _cache._now())

    entry = _cached(_top_performers_key(sector_key, period, market), ttl_for, fetch)
    return TopPerformers(
        performers=entry["performers"],
        as_of=_iso_utc(entry[FETCHED_AT]),
        next_refresh_at=_iso_utc(entry["refreshAt"]),
        age_seconds=_age_seconds(entry[FETCHED_AT]),
    )


# ==========================================================================
# GET /stock/{symbol}/historic
# ==========================================================================
_HOURLY_RETENTION = Retention(HOURLY_RETENTION_DAYS, "hourly", "a daily period (WEEK, MONTH...)")

# period -> bars fetched and record granularity reported
_BARS = {
    Period.DAY: Bars(HOURLY_INTERVAL, "1h", _HOURLY_RETENTION),
    Period.WEEK: Bars(DAILY_INTERVAL, "1d", None),
    Period.MONTH: Bars(DAILY_INTERVAL, "1d", None),
    Period.HALF_YEAR: Bars(DAILY_INTERVAL, "2wk", None),
    Period.YEAR: Bars(DAILY_INTERVAL, "2wk", None),
    Period.FIVE_YEAR: Bars(DAILY_INTERVAL, "1mo", None),
}

# period -> downsampler applied to the window's daily bars
_DOWNSAMPLE = {
    Period.HALF_YEAR: _fortnightly,
    Period.YEAR: _fortnightly,
    Period.FIVE_YEAR: _monthly,
}


@router.get("/{ticker}/historic")
def get_historic_prices(
    ticker: str,
    response: Response,
    period: Period = Query(Period.DAY, description="Look-back window. Case-insensitive. Default DAY."),
    reference_date: Optional[str] = _REFERENCE_DATE_QUERY,
):
    """OHLC price series for `ticker` over the chosen period.

    The window ends on D', the last trading day on or before
    `referenceDate` (default: today):

    | period    | window                          | one record per         | `datetime` format           |
    |-----------|---------------------------------|------------------------|-----------------------------|
    | DAY       | the session on D'               | hour (hourly bar)      | ISO-8601 w/ exchange offset |
    | WEEK      | the 5 sessions ending on D'     | trading day            | YYYY-MM-DD                  |
    | MONTH     | 30 calendar days ending on D'   | trading day            | YYYY-MM-DD                  |
    | HALF_YEAR | 182 calendar days ending on D'  | fortnight (14-day bin) | YYYY-MM-DD                  |
    | YEAR      | 365 calendar days ending on D'  | fortnight (14-day bin) | YYYY-MM-DD                  |
    | FIVE_YEAR | 5 years ending on D'            | calendar month         | YYYY-MM-DD                  |

    Response::

        {
          "ticker": "AAPL",
          "symbol": "AAPL",
          "period": "WEEK",
          "interval": "1d",
          "referenceDate": "2026-10-25",
          "window": {"start": "2026-10-19", "end": "2026-10-23"},
          "count": 5,
          "data": [
            {"datetime": "2026-10-19", "open": 171.9, "high": 173.2, "low": 171.4, "close": 172.34},
            ...
          ]
        }

    * Each record is one bar's Open / High / Low / Close, so the window's
      traded extremes are `max(high)` and `min(low)` over `data`, and the
      record they sit in says when (to the hour for DAY, to the day
      otherwise). Fortnight/month records are aggregates of their bin:
      first open, highest high, lowest low, last close, stamped with the
      bin's last trading day; bins are anchored at the newest bar so the
      final record always ends on the window's last close. DAY includes
      the running hourly bar while the market is open.
    * `referenceDate` is the date asked for (today when omitted), `window`
      the exchange-local dates actually served: `end` is D' (a Sunday
      resolves to the Friday before), `start` the first session of a
      DAY/WEEK window or `end - 29/181/364 days / 5 years` for the
      calendar periods.
    * With `referenceDate=YYYY-MM-DD[,YYYY-MM-DD...]` (up to 5 unique
      dates) the response is keyed by date, in the order given::

        {
          "ticker": "BRK.B", "symbol": "BRK-B", "period": "WEEK", "interval": "1d",
          "results": {
            "2026-10-25": {"window": {"start": "2026-10-19", "end": "2026-10-23"}, "count": 5, "data": [...]},
            "2010-01-01": null
          }
        }

      An entry is `null` only when nothing traded on or before that date
      (before the listing); the request is 404 only if every entry is
      null.
    * `ticker` echoes the request; `symbol` is the symbol Yahoo actually
      answered for - they differ only for US share classes typed with a
      dot (BRK.B -> BRK-B), which are retried in Yahoo's dash form.
    * Upstream cost: one chart call per window (dotted symbols may be
      retried once) the first time; the same window is then served from
      the cache - for a day when it ends before today, for minutes when it
      reaches today (`X-Cache: HIT | MISS | STALE`; STALE = an expired
      entry served because the budget was exhausted or Yahoo failed).
      Invalid input (malformed or duplicate dates, more than 5, future
      dates, DAY older than Yahoo's ~730-day hourly retention) is rejected
      with 422 before any call.
    """
    downsample = _DOWNSAMPLE.get(period)

    def render(df: pd.DataFrame, intraday: bool) -> Optional[dict]:
        if downsample is not None and not df.empty:
            df = downsample(df)
        records = _to_records(df, intraday)
        return {"count": len(records), "data": records} if records else None

    with cache_trace() as trace:
        body = _serve(ticker, period, reference_date, _BARS[period], render)
    trace.apply(response)
    return body


# ==========================================================================
# Upstream budget (read-only)
# ==========================================================================
def upstream_budget() -> dict:
    """How much of the hourly upstream budget is left; used by /status."""
    return {"per_hour": UPSTREAM_CALL_BUDGET_PER_HOUR, "remaining": _limiter.remaining()}
