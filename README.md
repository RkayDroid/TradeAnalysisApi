# TradeAnalysis Desk

A small FastAPI service exposing stock data from Yahoo Finance (via
[yfinance](https://github.com/ranaroussi/yfinance)) — snapshots, analyst
insights and OHLC history — the **list of sectors** and each sector's **top
performers** (today or over the last year, by company size), plus **registered
users**, their **watchlists** (named, ordered lists of symbols) and their
**portfolio** (cash and recorded stock purchases), all
snapshot, a symbol's insights, a chart window) with TTLs that follow the data — minutes for
anything live, a day for insights and for a window that ended before today — and served
stale when Yahoo cannot be reached (see *Caching*). A hard upstream rate
limiter keeps the real calls inside yfinance's informal free-tier budget
of **~2000 requests/hour**.

```
pip install -r requirements.txt
uvicorn main:app --reload
open http://127.0.0.1:8000/docs
```

### Running in the sandbox (or on any externally-managed Python)

The sandbox's system Python ships FastAPI, uvicorn and pandas but **not
yfinance** (nor `curl_cffi`, nor pytest), and refuses `pip install`
outright (PEP 668, "externally managed"). Use a virtualenv in `.venv`
(git-ignored):

```
cd /workspace/TradeAnalysis-lite
python3 -m venv .venv                          # once
.venv/bin/pip install -r requirements-dev.txt  # once (app + test deps)
source .venv/bin/activate                      # per shell
uvicorn main:app --reload                      # http://127.0.0.1:8000/docs
pytest                                         # offline suite
```

* The server needs ~5–10 s to start in the sandbox (importing pandas and
  yfinance); wait for `Application startup complete.` before calling it.
* Without `source .venv/bin/activate`, call `.venv/bin/uvicorn` /
  `.venv/bin/pytest` directly — the bare `uvicorn` on the sandbox's `PATH`
  is the system one and fails with `No module named 'yfinance'`.
* **Yahoo Finance is not reachable from the sandbox** (its network only
   resolves PyPI): the server starts and `/status`, `/sector`, `/user`,
  every `/portfolio` route and watchlist create/rename/delete work, but every call that needs Yahoo —
  `/stock/...`, `/sector/{sector}/top-performers`, and `GET`/`PUT
  /watchlist` for a list with symbols —
  answers `502` ("Could not resolve host"). Develop against the offline
  suite (its fake yfinance) and run the live tests
  (`LIVE_YF=1 pytest tests/test_live_yfinance.py -v`) on a machine with
  internet access.
* `requirements.txt` sets floors only, so a fresh install takes the newest
  releases (at the time of writing yfinance 1.7.0, FastAPI 0.162, pandas
  3.1); the offline suite passes on them.
* The server writes its cache and state under `.cache/` (git-ignored);
  delete the directory to start from an empty state.

## API

All stock endpoints:

* upper-case the symbol (`/stock/aapl` == `/stock/AAPL`);
* accept `period` case-insensitively (`week`, `Week`, `WEEK`);
* return `404` when Yahoo has no data for the symbol/period, `422` for an
  invalid `period` (without spending any upstream budget), `429` when either
  our local hourly budget or Yahoo's own limiter is hit, and `502` for any
  other upstream failure — never a raw `500`;
* accept Yahoo-native dotted symbols (`SAP.DE`, `0700.HK`, `BARC.L`) as-is,
  and automatically retry US share classes typed with a dot (`BRK.B`) in
  Yahoo's dash form (`BRK-B`);
* carry an **`X-Cache: HIT | MISS | STALE`** header saying whether the
  answer came from the cache, from Yahoo, or from an expired cache entry
  because Yahoo was unavailable (`BYPASS` when the cache is switched
  off). Bodies are the same either way. `X-Cache` (and `Age`, on
  `/insights` and `/sector/{sector}/top-performers`) are exposed to
  browser scripts via CORS.

`period` values: `DAY`, `WEEK`, `MONTH`, `HALF_YEAR`, `YEAR`, `FIVE_YEAR`.

---

### 1. `GET /stock/{symbol}` — snapshot

```json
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
```

| field | source (yfinance `.info`) |
|---|---|
| `fulldayPrice` | `regularMarketPrice` — the live price during the session, the official close after it; falls back to `currentPrice`, then `previousClose` |
| `sector` | company profile; **null for ETFs, indices and funds** |
| `displayName` | `displayName`, falling back to `shortName` (ETFs have no display name) |
| `longName` | `longName`, falling back to `shortName` |
| others | passed through as-is |

Upstream cost: **2 requests per call** (`.info` is `quoteSummary` + `quote`)
— once per `MWL_SNAPSHOT_TTL_SECONDS` (5 min); repeats within that are
cache hits. The `.info` fetch also refreshes the `/insights` entry (below).
A stock that was just ranked by `/sector/{sector}/top-performers` costs
**0**: that screener call already refreshed its snapshot (see *Caching*).

---

### 2. `GET /stock/{symbol}/insights` — analyst consensus, price targets, financial health

```json
{
  "ticker": "AAPL",
  "symbol": "AAPL",
  "asOf": "2026-10-21T18:03:12Z",
  "currency": "USD",
  "financialCurrency": "USD",
  "recommendation":  {"recommendationKey": "buy", "recommendationMean": 1.9, "numberOfAnalystOpinions": 38},
  "priceTarget":     {"targetHighPrice": 300.0, "targetLowPrice": 200.0, "targetMeanPrice": 255.5, "targetMedianPrice": 250.0},
  "financialHealth": {"totalCash": 61550000256, "totalDebt": 105234000128, "revenueGrowth": 0.061, "profitMargins": 0.263}
}
```

| field | meaning (yfinance `.info`, Yahoo's `financialData` module) |
|---|---|
| `recommendationKey` | analyst consensus: `strong_buy`, `buy`, `hold`, `underperform`, `sell`; **null** when no analyst covers the symbol (Yahoo's `"none"`) |
| `recommendationMean` | consensus score, 1 (strong buy) … 5 (sell) |
| `numberOfAnalystOpinions` | analysts behind the consensus |
| `targetHigh/Low/Mean/MedianPrice` | analysts' 12-month price targets, in `currency` |
| `totalCash`, `totalDebt` | balance sheet, in `financialCurrency` |
| `revenueGrowth`, `profitMargins` | fractions (`0.061` = 6.1 %) |
| `asOf` | when these figures were fetched from Yahoo (UTC); the `Age` response header gives the same in seconds |
| `currency` | trading currency (the quote's and the price targets') |
| `financialCurrency` | reporting currency — differs from `currency` for e.g. foreign issuers listed in the US (TSM: `USD` / `TWD`) |

* Values are Yahoo's, passed through unrounded (integers stay integers);
  a NaN in `.info` is served as `null`.
* Every field is **nullable on its own**, never a whole group: ETFs,
  indices and funds get `200` with every figure `null`; a stock without
  analyst coverage gets `null` `recommendation`/`priceTarget` fields but
  keeps its `financialHealth`. `404` only for an unknown symbol.
* `ticker` / `symbol` and the dotted-symbol retry work as for the snapshot
  (`/stock/BRK.B/insights` → `"symbol": "BRK-B"`).
* **Caching:** the figures are cached for **24 hours**
  (`MWL_INSIGHTS_TTL_SECONDS`) as `{SYMBOL}:insights` — but every `.info`
  fetch rewrites them, including each refresh of `/stock/{symbol}` or a
  watchlist view (5 minutes). So a symbol that is also viewed as a
  snapshot is never more than 5 minutes old; only `/insights`-only
  traffic ever sees figures up to 24 hours old, and `asOf` / `Age` say so.
* Upstream cost: **0** while `{SYMBOL}:insights` is fresh — e.g. right
  after a snapshot or watchlist view of the symbol, or for 24 hours after
  the last fetch; otherwise `.info` (**2** requests), which refreshes the
  snapshot entry too. 50 symbols polled on `/insights` alone cost ~4
  calls/hour.
* `asOf` is the same on every `HIT` of an entry (the body is the one the
  fetch produced); on a `STALE` answer it shows how old the served
  figures really are.
* Yahoo's data, served as-is — not investment advice.

---

### 3. `GET /stock/{symbol}/historic?period=DAY[&referenceDate=…]` — OHLC price series

Default `period=DAY`. The window is defined by one rule:

> **D′** = the last trading day on or before `referenceDate` (default:
> today, in the exchange's time zone).

| period | window ending on D′ | bars fetched | one record per | `datetime` format | reach |
|---|---|---|---|---|---|
| `DAY` | the session on D′ | hourly | hour (Yahoo's hourly bars start at the open: 09:30, 10:30 … 15:30) | ISO-8601 with exchange UTC offset | ~730 days (Yahoo's hourly retention) |
| `WEEK` | the **5 sessions** ending on D′ | daily | trading day | `YYYY-MM-DD` | decades |
| `MONTH` | the **30 calendar days** ending on D′ | daily | trading day | `YYYY-MM-DD` | decades |
| `HALF_YEAR` | 182 calendar days ending on D′ | daily | fortnight (14-day bin) | `YYYY-MM-DD` | decades |
| `YEAR` | 365 calendar days ending on D′ | daily | fortnight (14-day bin) | `YYYY-MM-DD` | decades |
| `FIVE_YEAR` | 5 years (1827 days) ending on D′ | daily | calendar month | `YYYY-MM-DD` | decades |

That is what "1D / 5D" (sessions) and "1M / 6M / 1Y / 5Y" (calendar time
ending on the last session) mean on any chart.

`GET /stock/AAPL/historic?period=DAY` (Wednesday, 14:00 New York)

```json
{
  "ticker": "AAPL",
  "symbol": "AAPL",
  "period": "DAY",
  "interval": "1h",
  "referenceDate": "2026-10-21",
  "window": {"start": "2026-10-21", "end": "2026-10-21"},
  "count": 5,
  "data": [
    {"datetime": "2026-10-21T09:30:00-04:00", "open": 221.54, "high": 221.56, "low": 221.54, "close": 221.55},
    {"datetime": "2026-10-21T10:30:00-04:00", "open": 221.55, "high": 221.56, "low": 221.54, "close": 221.55},
    "...",
    {"datetime": "2026-10-21T13:30:00-04:00", "open": 221.55, "high": 221.56, "low": 221.54, "close": 221.55}
  ]
}
```

* **Each record is one bar's Open / High / Low / Close** (`high`/`low` are
  the true traded extremes of the bar, not closes). The window's high and
  low are therefore `max(high)` and `min(low)` over `data`, and the record
  they sit in says when — to the hour for `DAY`, to the day otherwise.
  Fortnight/month records are **aggregates of their bin**: first open,
  highest high, lowest low, last close, stamped with the bin's last
  trading day; bins are anchored at the newest bar, so the final record
  always ends on the window's last close. `DAY` includes the running
  hourly bar while the market is open. A bar without a close is skipped;
  a missing open/high/low is `null`.
* `interval` is the record granularity: `1h`, `1d`, `2wk` or `1mo`.
* **A weekend or holiday never comes back empty**: `referenceDate=2026-10-18`
  (a Sunday) is served as the window ending Friday 2026‑10‑16, and the
  response says so. Without `referenceDate`, "today" follows the same rule:
  during the session the window ends on today's partial session; before
  the open, or on a weekend, on the previous session.
* Every response carries **`referenceDate`** (the date asked for, or today)
  and **`window: {start, end}`** — exchange-local dates, both inclusive.
  `end` is D′. `start` is the first session of a `DAY`/`WEEK` window, and
  `end − 29 / 181 / 364 / 1826 days` for the calendar periods whether or
  not that day traded.
* `ticker` echoes the request; `symbol` is the symbol Yahoo actually
  answered for. They differ only for US share classes typed with a dot
  (`/stock/BRK.B/historic` → `"ticker": "BRK.B", "symbol": "BRK-B"`).

#### `referenceDate` — end the window on given date(s)

One `YYYY-MM-DD`, or up to **5** unique dates separated by commas
(whitespace tolerated). The response is then keyed by the dates **as
given**, in the order given, under `results`:

`GET /stock/AAPL/historic?period=WEEK&referenceDate=2026-10-18` (a Sunday;
Wednesday 2026‑10‑14 was a holiday, so the 5 sessions span 8 days)

```json
{
  "ticker": "AAPL",
  "symbol": "AAPL",
  "period": "WEEK",
  "interval": "1d",
  "results": {
    "2026-10-18": {
      "window": {"start": "2026-10-09", "end": "2026-10-16"},
      "count": 5,
      "data": [
        {"datetime": "2026-10-09", "open": 221.2,  "high": 221.22, "low": 221.19, "close": 221.21},
        {"datetime": "2026-10-12", "open": 221.28, "high": 221.31, "low": 221.28, "close": 221.3},
        {"datetime": "2026-10-13", "open": 221.31, "high": 221.34, "low": 221.31, "close": 221.33},
        {"datetime": "2026-10-15", "open": 221.37, "high": 221.39, "low": 221.37, "close": 221.38},
        {"datetime": "2026-10-16", "open": 221.4,  "high": 221.42, "low": 221.4,  "close": 221.41}
      ]
    }
  }
}
```

* A date on or before which nothing ever traded (before the listing) is
  `null`; the request is `404` only if **every** date is null.
* Rejected with `422`, **before any upstream call** (the whole list is
  validated first, the message names the item): more than 5 dates,
  duplicates, empty items (`a,,b`, trailing comma), malformed or
  impossible dates (`2026-02-30`), dates in the future, and `DAY` windows
  older than Yahoo's ~730-day hourly retention. A date one day ahead of
  UTC is accepted so exchanges east of UTC can ask for their current local
  date.
* **Upstream cost: 1 request per window** (one per date), a `start/end`
  call covering the window plus a 14‑day look-back from which D′ is
  resolved — the first time. The same window is then served from the
  cache: for a day when it ends before today (the bars are final), for 5
  minutes when it reaches today. If the hourly budget runs out part-way
  through a list, dates with an expired entry are served stale
  (`X-Cache: STALE`); one without any is `429` for the whole request.

---

### 4. Sectors — `GET /sector`, `GET /sector/{sector}/top-performers`

#### `GET /sector` — the list of sectors

The 11 sectors Yahoo Finance classifies equities into, ordered by name:

```json
{
  "count": 11,
  "sectors": [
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
    {"key": "utilities", "name": "Utilities"}
  ]
}
```

| field | meaning |
|---|---|
| `name` | Yahoo's display name — exactly what `/stock/{symbol}` serves as `sector` (null there for ETFs, indices and funds) |
| `key` | Yahoo's URL-safe id for the same sector (`sectorKey`) |

* Yahoo uses Morningstar's sector scheme, not GICS: `Consumer Cyclical` /
  `Consumer Defensive` / `Healthcare` rather than `Consumer Discretionary`
  / `Consumer Staples` / `Health Care`.
* **Upstream cost: 0.** The list is reference data that ships with the
  service (`sectors.py`) — not a cache entry and not stored state — so it
  is served the same with the budget exhausted, Yahoo down or the cache
  off, and carries no `X-Cache` header. The offline tests check it
  against yfinance's own sector table and the values Yahoo's screener
  accepts; an opt-in live test checks each `key` against Yahoo.
* The route is top-level because `/stock/{symbol}` would read
  `/stock/sectors` as a symbol.

#### `GET /sector/{sector}/top-performers?limit=10&period=today&market=mid-large` — a sector's best stocks, hourly

The sector's best stocks of one size band, by **today's session change**
(latest price vs the previous close; `period=today`, the default) or by the
**change over the last 52 weeks** (`period=last-year`), from Yahoo's equity
screener, refreshed on the clock hour. Without `period` and `market` it is
the same list as before those parameters existed (today, market cap ≥ $2B),
minus rows whose own values contradict the filters (below):

`GET /sector/technology/top-performers?limit=2` (= `period=today&market=mid-large`)

```json
{
  "sector": {"key": "technology", "name": "Technology"},
  "period": "today",
  "market": "mid-large",
  "rankedBy": "changePercent",
  "region": "us",
  "filters": {"minMarketCap": 2000000000, "maxMarketCap": null, "minPrice": 5},
  "asOf": "2026-11-16T15:00:04Z",
  "nextRefreshAt": "2026-11-16T16:00:00Z",
  "count": 2,
  "performers": [
    {"rank": 1, "symbol": "XYZ", "name": "Xyz Corp", "price": 51.2, "change": 4.1, "changePercent": 8.7,
     "previousClose": 47.1, "fiftyTwoWeekChangePercent": 63.2, "marketCap": 12000000000, "volume": 8100000,
     "currency": "USD", "exchange": "NMS", "marketState": "REGULAR", "marketTime": "2026-11-16T14:59:58Z"},
    {"rank": 2, "symbol": "ABC", "...": "..."}
  ]
}
```

| query parameter | values | meaning |
|---|---|---|
| `period` | **`today`** (default), `last-year` | what the ranking measures: today's session change (Yahoo sort field `percentchange`), or the price change over the last 52 weeks (`fiftytwowkpercentchange`) |
| `market` | `small`, `mid`, `large`, **`mid-large`** (default) | which companies compete, by market cap: `small` $300M–$2B, `mid` $2B–$10B, `large` $10B and more, `mid-large` $2B and more (lower bound inclusive, upper exclusive, so `small` / `mid` / `large` never overlap) |
| `limit` | 1–20, default 10 | how many rows, best first |

`period=last-year` ranks by Yahoo's 52-week change as Yahoo computes it —
one screener request, the same cost as `today` — rather than by a return
computed here from price history (one chart request per stock). It may
therefore not match a `YEAR` window of `/stock/{symbol}/historic` exactly.

`market=mid-large` is mid and large caps **in one ranking** — its own
screener request and cache entry, not `mid` and `large` merged — and the
default, so clients that send no `market` keep getting the list they got
before (the same query to Yahoo). Ask for `small`, `mid` or `large` to
rank within one size band.

**Every served row agrees with `filters`.** Yahoo's screener decides
membership on its own intraday figures (`intradaymarketcap`,
`intradayprice`), which for some stocks disagree with the quote the
row shows — a live "small cap" came back with a quoted `marketCap` of
$8.8B (typically a company with several share classes, where one figure
counts only the listed class). So the service asks Yahoo for **50** rows
(still one request), drops those whose own `marketCap` is outside
[`minMarketCap`, `maxMarketCap`) or whose `price` is below `minPrice`,
and keeps the best 20 of the rest — a dropped row is replaced by the
next best, not left as a gap. A missing `marketCap` / `price` is not a
contradiction (Yahoo's figures let the stock through). Rare side effect:
a stock right at a band edge whose two figures fall on opposite sides of
it appears in neither band.

`GET /sector/technology/top-performers?period=last-year&market=mid&limit=1`

```json
{
  "sector": {"key": "technology", "name": "Technology"},
  "period": "last-year",
  "market": "mid",
  "rankedBy": "fiftyTwoWeekChangePercent",
  "region": "us",
  "filters": {"minMarketCap": 2000000000, "maxMarketCap": 10000000000, "minPrice": 5},
  "asOf": "2026-11-16T15:00:04Z",
  "nextRefreshAt": "2026-11-16T16:00:00Z",
  "count": 1,
  "performers": [
    {"rank": 1, "symbol": "ABC", "name": "Abc Inc.", "price": 90.0, "change": 0.2, "changePercent": 0.22,
     "previousClose": 89.8, "fiftyTwoWeekChangePercent": 140.5, "marketCap": 6000000000, "volume": 2100000,
     "currency": "USD", "exchange": "NYQ", "marketState": "REGULAR", "marketTime": "2026-11-16T14:59:58Z"}
  ]
}
```

Every row carries **both** figures under their own names — today's
`changePercent` and the 52-week `fiftyTwoWeekChangePercent` — whatever the
period, and `rankedBy` names the one the ranking uses (read
`row[rankedBy]` for "the score"). A field always means the same thing, and
a table can show both columns for either ranking.

`period` and `market` are case-insensitive (`Last-Year`, `MID`). Yahoo's
screener has no week or month return for stocks, so there is no `week` /
`month` period (ranking those would take one chart request per stock).

| field | meaning |
|---|---|
| `sector` | the sector asked for — `{sector}` is a key or a name from `GET /sector`, case-insensitive (`technology`, `Technology`, `financial services`) |
| `period`, `market` | the values used (defaults applied) |
| `rankedBy` | the row field the ranking uses: `changePercent` (`today`) or `fiftyTwoWeekChangePercent` (`last-year`) |
| `region`, `filters` | who competes: **US** stocks of the sector in the `market` band (`minMarketCap` inclusive, `maxMarketCap` exclusive, `null` = no upper bound) priced at least **$5** |
| `asOf` | when Yahoo was asked (UTC); the `Age` header says the same in seconds |
| `nextRefreshAt` | when the data is next due: the top of the next hour |
| `rank` | 1 = best `rankedBy` value; a null value ranks last |
| `changePercent` | today's change in **percent** (`8.7` = +8.7 %); `change` the same in `currency` |
| `fiftyTwoWeekChangePercent` | the price change over the last 52 weeks, in **percent**; served for both periods. It is **Yahoo's own figure**, not computed from the dividend-adjusted closes `/historic` serves, so the two can differ slightly (dividends paid in the year, Yahoo's choice of base day) |
| `price`, `previousClose`, `marketCap`, `volume`, `currency`, `exchange` | Yahoo's quote values, unrounded; NaN or missing → `null` |
| `marketState`, `marketTime` | Yahoo's market state (`PRE`, `REGULAR`, `POST`, `CLOSED`…) and the quote's time (UTC) — before the open and at weekends today's change is the **last session's**, and these say so |

* Fewer rows than `limit` when fewer stocks qualify (likelier for a small
  sector's `large` or `mid` band), or when more than 30 of Yahoo's 50
  rows contradict the filters. The best performers of a falling sector can be
  negative — they are still its best.
* `404` for an unknown sector and `422` for a `limit` outside 1–20 or an
  unknown `period` / `market`, all **before any upstream call**; `429` /
  `502` as for every endpoint.
* **Refresh: on demand, on the clock.** The first request after each full
  hour asks Yahoo; every other request that hour is a cache hit, whatever
  its `limit` (the entry holds the top 20). Each `period` × `market`
  combination is its own entry, fetched and refreshed on its own (so
  `mid`, `large` and `mid-large` can be up to an hour apart — compare
  their `asOf`). An entry fetched at 13:59 is still refreshed at 14:00,
  so all sectors show the same hourly edition. No request, no call: there
  is no background job.
* **Upstream cost: 1 screener request per sector, period and market per
  hour**, at most — every combination (11 sectors × 2 periods × 4
  `market` values) polled continuously costs ≤ 88 calls/hour (4.9 % of the
  budget); the default alone, ≤ 11.
* **Consistent with `/stock/{symbol}`.** The screener call also refreshes
  the `/stock/{symbol}` snapshot of every stock in the list (see
  *Caching*): for the next 5 minutes `/stock/{symbol}` — and a watchlist
  holding it — shows the **same `price`** (`fulldayPrice`), name,
  exchange, currency and sector as the list, as a cache hit. After that
  the snapshot refreshes on its own every 5 minutes while the list stays
  until the hour, so their prices drift apart again during the session
  (`asOf` says how old the list is); identity fields always agree.
* If the hourly refresh fails (budget exhausted, Yahoo down), the previous
  hour's data is served with `X-Cache: STALE` — `asOf` and
  `nextRefreshAt` (then in the past) show how old — for up to
  `MWL_STALE_MAX_AGE_SECONDS` (1 h) past its expiry; after that, 429/502.
* The refresh interval is `MWL_TOP_PERFORMERS_REFRESH_SECONDS` (3600),
  counted from the top of the hour (900 → :00, :15, :30, :45), for both
  periods. Region, price floor, the size bands
  (`TOP_PERFORMERS_MARKET_CAPS`) and the period's sort field
  (`TOP_PERFORMERS_RANKINGS`) are constants in `stock_router.py`; the
  period and the whole universe are part of the cache key.

---

### 5. Users — `POST /user`, `GET /user/{userId}/watchlists`

The lightest possible user management: a user is a **registered id**, no
authentication or profile. It exists so a watchlist can only be created
for a user the service knows, and so a user's watchlists can be listed.
Ids are trimmed and matched **case-insensitively** (`alice` / `Alice` are
one user); responses echo the spelling used at registration. Users are
persisted in the state database like watchlists. Neither route makes
upstream calls.

#### `POST /user` → `201`

```json
{"userId": "alice"}
```
```json
{"userId": "alice"}
```

`409` if already registered; `422` for a blank id, one containing
whitespace or `/`, or longer than 100 characters.

#### `GET /user/{userId}/watchlists`

Ids and names only, oldest first — use `GET /watchlist/{id}` for the live
view. `404` for an unregistered user.

```json
{
  "userId": "alice",
  "count": 2,
  "watchlists": [
    {"watchListId": "k3Zp9QaB", "watchListName": "Tech"},
    {"watchListId": "Qw8rT2vM", "watchListName": "ETFs"}
  ]
}
```

---

### 6. Watchlists — `POST` / `GET` / `PUT` / `DELETE /watchlist`

A watchlist is a **named, ordered list of symbols owned by a registered
user** (`POST /user` first; an unknown `userId` is `422` and nothing is
stored). It lives in the SQLite **state database** (`watchlist_store.py`,
`state_db.py`; `MWL_STATE_DB`, default `.cache/market_watch_state.sqlite`),
so it survives restarts — behind a small `WatchlistStore` interface so
another backend can replace it. The state database is separate from the
L2 cache file: cache entries expire, get evicted and can be cleared with
`DELETE /cache`; stored state does none of that.

| route | what | upstream cost |
|---|---|---|
| `POST /watchlist` | create | 0 |
| `GET /watchlist/{id}` | the list with a `/stock/{symbol}` snapshot per position | 2 per symbol not in the cache |
| `PUT /watchlist` | rename and/or **replace** the ordered symbols (add / remove / re-order) | 2 per symbol not in the cache |
| `DELETE /watchlist/{id}` | delete | 0 |

Rules, applied the same way everywhere:

* symbols are normalised like `/stock/{symbol}` (trimmed, upper-cased),
  must be unique within a list, and a list holds at most **50** symbols
  (`MAX_SYMBOLS`; a `GET` costs 2 upstream calls per symbol whose
  snapshot is not cached);
* symbols are **not** looked up on Yahoo when written (that would spend
  2 calls per symbol of the hourly budget on every save); an unknown one
  shows up in `GET` as an `{"ticker", "error"}` entry instead of a snapshot;
* **a user cannot have two watchlists with the same name** → `409`. The
  name is compared case-insensitively and trimmed (`Tech`/`tech`), on
  create and on rename, and `userId` is matched the way `/user` defines
  it; the rule is an index in the store, so no write path can bypass it. An unknown
  `watchListId` → `404`; invalid input → `422` — all before any upstream
  call;
* `watchListId` is a **short random id** (8 alphanumerics, case-sensitive,
  e.g. `k3Zp9QaB`) — easy to read and paste into a URL; collisions are
  checked on allocation;
* `GET`/`PUT` answer `429` if the hourly budget runs out part-way and
  `502` on any other upstream failure — for the whole request, as
  multi-date `/historic` does — unless every affected symbol has an
  expired snapshot to fall back on (`X-Cache: STALE`). The header is
  `HIT` only when every snapshot in the view came from the cache.

#### `POST /watchlist` → `201`

```json
{"userId": "alice", "watchListName": "Tech", "symbols": ["aapl", "MSFT", "SAP.DE"]}
```
```json
{"userId": "alice", "watchListName": "Tech", "watchListId": "k3Zp9QaB"}
```

`symbols` is optional (default `[]`). `userId` must be registered and is
echoed as registered (`"ALICE"` in the request → `"alice"` in the
response).

#### `GET /watchlist/{id}`

`symbols` is keyed by **position** (1-based, in the list's order); every
value is exactly the `/stock/{symbol}` response:

```json
{
  "watchListId": "k3Zp9QaB",
  "userId": "alice",
  "watchListName": "Tech",
  "count": 3,
  "symbols": {
    "1": {"ticker": "AAPL", "sector": "Technology", "fulldayPrice": 347.725, "currency": "USD", "symbol": "AAPL",
          "language": "en-US", "longName": "Apple Inc.", "exchange": "NMS", "market": "us_market", "displayName": "Apple"},
    "2": {"ticker": "MSFT", "...": "..."},
    "3": {"ticker": "NOPE", "error": "Ticker NOPE not found."}
  }
}
```

#### `PUT /watchlist` → the `GET` view of the new state

Send the new name and/or the **complete** symbol list in the wanted order;
a field that is left out keeps its current value (at least one must be
given, else `422`). `symbols` is `{position: symbol}` — taken in position
order, positions need not be contiguous, the response renumbers them
1..N — or a plain list. `{}` / `[]` empties the list.

```json
{"watchListId": "k3Zp9QaB", "watchListName": "Tech & ETFs"}                                      rename only
{"watchListId": "k3Zp9QaB", "symbols": {"1": "MSFT", "2": "AAPL", "3": "VTI"}}                   symbols only
{"watchListId": "k3Zp9QaB", "watchListName": "Tech & ETFs", "symbols": ["MSFT", "AAPL", "VTI"]}  both
```

#### `DELETE /watchlist/{id}` → `200`

```json
{"watchListId": "k3Zp9QaB", "deleted": true}
```


### 7. Portfolio — `POST` / `GET` / `DELETE /portfolio`, `POST /portfolio/{id}/lots`

A portfolio is a registered user's **record book**: cash balances per
currency and the stock purchases ("lots") they made. **One portfolio per
user.** It lives in the state database next to users and watchlists
(`portfolio_store.py`: tables `portfolios` and `portfolio_lots`), so it
survives restarts. Nothing is priced against Yahoo: **no portfolio route
makes an upstream call**, and every write returns what was stored.

| route | what | success | errors |
|---|---|---|---|
| `POST /portfolio` | create the user's portfolio with its cash | `201` | `422` user not registered / invalid input; `409` user already has one |
| `GET /portfolio/{portfolioId}` | cash, summary by currency, lots | `200` | `404` unknown id |
| `GET /portfolio?userId=alice` | the same, found by user — how a client learns the `portfolioId` | `200` | `404` user not registered or has no portfolio; `422` no `userId` |
| `DELETE /portfolio/{portfolioId}` | delete the portfolio, its cash and all its lots | `200` | `404` unknown id |
| `POST /portfolio/{portfolioId}/lots` | record a purchase | `201` | `404` unknown id; `422` invalid input |

Rules:

* **cash** is one balance per currency, set when the portfolio is
  created (it cannot be changed afterwards in this version): 3-letter
  codes, upper-cased (`usd` and `USD` together are a `422`), amounts
  `≥ 0`;
* a **lot** is one purchase — buying the same stock again, at the same or
  a different price, is another lot. `symbol` is taken as valid (trimmed
  and upper-cased only, ≤ 20 characters); `tradeDate` is `YYYY-MM-DD`;
  `quantity` (fractional shares allowed) and `price` (per share) are
  `> 0`; `currency` is **required**, the price's 3-letter code. Lots
  cannot be edited or removed one by one in this version;
* amounts are `Decimal` end to end (stored as text, no binary-float
  drift), below 10¹² with at most 8 decimal places; responses give them
  as plain JSON numbers — prices, cash and costs always with a fraction
  (`200.0`), whole share counts as integers;
* `userId` is matched case-insensitively and echoed as registered;
  `portfolioId` / `lotId` are short random ids like `watchListId`.

#### `POST /portfolio` → `201`

```json
{"userId": "alice", "cash": {"USD": 1500.00, "EUR": 250}}
```
```json
{"portfolioId": "Pf3kQ9xZ", "userId": "alice", "cash": {"EUR": 250.0, "USD": 1500.0}}
```

`cash` is optional (default `{}`).

#### `POST /portfolio/{portfolioId}/lots` → `201`

```json
{"symbol": "aapl", "tradeDate": "2025-01-15", "quantity": 5, "price": 200.00, "currency": "usd"}
```
```json
{"lotId": "e5F6g7H8", "portfolioId": "Pf3kQ9xZ", "symbol": "AAPL", "tradeDate": "2025-01-15",
 "quantity": 5, "price": 200.0, "currency": "USD"}
```

#### `GET /portfolio/{portfolioId}` and `GET /portfolio?userId=alice` → `200` (same body)

```json
{
  "portfolioId": "Pf3kQ9xZ", "userId": "alice",
  "cash": {"EUR": 250.0, "USD": 1500.0},
  "summary": {
    "EUR": {"costBasis": 1524.0, "positions": [
      {"symbol": "SAP.DE", "quantity": 8, "averageCost": 190.5, "costBasis": 1524.0, "lotCount": 1}]},
    "USD": {"costBasis": 2750.0, "positions": [
      {"symbol": "AAPL", "quantity": 15, "averageCost": 183.333333, "costBasis": 2750.0, "lotCount": 2}]}
  },
  "lotCount": 3,
  "lots": [
    {"lotId": "a1B2c3D4", "symbol": "AAPL",   "tradeDate": "2024-03-01", "quantity": 10, "price": 175.0, "currency": "USD"},
    {"lotId": "e5F6g7H8", "symbol": "AAPL",   "tradeDate": "2025-01-15", "quantity": 5,  "price": 200.0, "currency": "USD"},
    {"lotId": "Zx9Yw8Vu", "symbol": "SAP.DE", "tradeDate": "2025-06-02", "quantity": 8,  "price": 190.5, "currency": "EUR"}
  ]
}
```

* `summary` is computed on every read from the lots: grouped by
  currency, then by symbol (both alphabetical). `costBasis` = Σ quantity
  × price; `averageCost` = costBasis / quantity, rounded half-even to 6
  decimal places (the only rounded figure). No currency conversion and
  no market value. A currency with cash but no lots is not in it; the
  same symbol bought in two currencies is a position under each. `{}`
  when there are no lots.
* `lots` are ordered by trade date, then in the order they were recorded.

#### `DELETE /portfolio/{portfolioId}` → `200`

```json
{"portfolioId": "Pf3kQ9xZ", "deleted": true}
```

The user can then create a new portfolio.

---

### Utility

* `DELETE /cache` — empty the upstream cache, **both tiers**, and reset
  its counters; the next request for anything is a live call again.
    Users, watchlists and portfolios are untouched (stored state, not cache). Returns
 `{"cleared": {"l1": 14, "l2": 14}, "cache": {…as in /status…}}`. If
  `MWL_ADMIN_TOKEN` is set the route requires the same value in an
  `X-Admin-Token` header (`401` otherwise); unset — the development
  default — it is open.
* `GET /status` — liveness, how much of the hourly upstream budget is
  left, the cache (outcome counters plus each tier's details) and where
  the stored state lives.

  ```json
  {
    "status": "online", "message": "API is running successfully",
    "upstream_budget": {"per_hour": 1800, "remaining": 1787},
    "cache": {
      "enabled": true, "hits": 7, "misses": 8, "stale": 1, "promotions": 0,
      "l1": {"backend": "memory", "entries": 6, "max_entries": 1024},
      "l2": {"backend": "sqlite", "path": ".cache/market_watch_cache.sqlite",
             "entries": 6, "bytes": 8809, "max_bytes": 268435456, "enabled": true}
    },
    "state": {"backend": "sqlite", "path": ".cache/market_watch_state.sqlite",
              "schema_version": 1, "users": 2, "watchlists": 3,
              "portfolios": 1, "portfolio_lots": 3}
  }
  ```

  `promotions` counts L2 hits that refilled L1 (what the disk tier
  contributes after a restart). When the disk tier is off, `l2` is
  `{"backend": "sqlite", "enabled": false, "reason": "..."}`
  (`disabled`, or the error that closed it); `l2.errors` appears once
  any disk operation has failed.
* `GET /status/{symbol}` — what the cache holds for **one symbol**
  (everything under its `{SYMBOL}:` prefix), read-only: no upstream call,
  and the cache is left exactly as it was (no LRU touch, no L2→L1
  promotion, no counters). Open like `/status`.

  ```json
  {
    "symbol": "AAPL", "cacheEnabled": true,
    "info":     {"unknownSymbol": false, "source": "info", "state": "fresh", "storedAt": "2026-10-21T18:03:12Z",
                 "expiresAt": "2026-10-21T18:08:12Z", "ageSeconds": 41, "ttlSeconds": 300, "tiers": ["l1", "l2"]},
    "insights": {"unknownSymbol": false, "state": "fresh", "storedAt": "2026-10-21T18:03:12Z",
                 "expiresAt": "2026-10-22T18:03:12Z", "ageSeconds": 41, "ttlSeconds": 86400, "tiers": ["l1", "l2"]},
    "alias": null,
    "charts": [{"interval": "1d", "firstDay": "2026-10-02", "dayAfter": "2026-10-17", "bars": 11,
                "state": "stale", "storedAt": "…", "expiresAt": "…", "ageSeconds": 530, "ttlSeconds": 86400,
                "tiers": ["l2"]}]
  }
  ```

  `state` is `fresh` (served without a call) or `stale` (expired, still
  served if Yahoo cannot be reached; entries past that are not listed).
  `unknownSymbol: true` is a remembered "Yahoo has no such symbol".
  `info.source` says where the snapshot came from: `info` (a `.info`
  fetch) or `sector-screener` (seeded by a top-performers fetch).
  `tiers` shows memory (`l1`) and/or disk (`l2`) — after a restart an
  entry is `l2`-only until it is next read. A symbol with nothing cached
  is `200` with empty sections. Keys follow the symbol as requested:
  `BRK.B` (with `alias.yahooSymbol: "BRK-B"`) and `BRK-B` are separate.

## Upstream request budget

Yahoo's chart endpoint takes **one symbol per request** and retains intraday
bars for a limited time only (~60 days for sub-hourly bars, 730 days for
hourly), so there is no way to batch symbols or to get long windows at
intraday resolution. What each API call costs:

| API call | Yahoo call(s) |
|---|---|
| `/stock/{symbol}` | `quoteSummary` + `quote` (= yfinance `.info`) → **2** per cache miss |
| `/stock/{symbol}/insights` | `.info` → **2** per miss of `{SYMBOL}:insights` (fresh 24 h, and rewritten by every snapshot / watchlist fetch of the symbol) |
| `/historic` | `start/end @ 60m` (DAY) or `@ 1d` → **1 per window** (one per `referenceDate`, ≤ 5) per cache miss |
| `GET`/`PUT /watchlist` | one `/stock/{symbol}` snapshot per symbol → **2 per symbol** (≤ 50) per cache miss |
| `/sector/{sector}/top-performers` | one screener request → **1 per sector, `period` and `market` per hour** at most (any `limit`) |
 `POST`/`DELETE /watchlist`, `/user` routes, `/portfolio` routes, `/sector` | **0** |

Every window is one `start/end` call: the period's nominal span plus a
14-day look-back (so D′ can be resolved from the bars that come back),
clamped to Yahoo's retention for the bar size. Dotted symbols that need
the dash retry pay once more, the first time only (see *Caching*).
yfinance itself adds a one-off, uncounted timezone-lookup request the
first time a process sees a symbol.

* **Limiter**: real upstream calls are counted in a sliding 60-minute
  window capped at `UPSTREAM_CALL_BUDGET_PER_HOUR = 1800` (10% headroom
  under 2000 for other traffic on the same IP). Beyond that the API
  serves what it can from expired cache entries and returns `429` for
  the rest, instead of hammering Yahoo and risking an IP block. Every
  real HTTP request counts, including fallbacks, dash retries and both
  halves of `.info`; cache hits cost nothing. `GET /status` shows the
  remaining budget.
* Practical consequence: with the default TTLs a symbol costs at most
  2 + 1 per open window per 5 minutes however often it is polled, so a
  dashboard refreshing a 50-symbol watchlist every few seconds spends
  100 calls per 5 minutes (1200/hour) instead of 100 per refresh.

The limiter lives in `rate_limit.py` and is per-process (threads are
fine). For multiple workers or instances, back it — and the cache — with
Redis so the budget is global.

## Caching

Every upstream result is cached **per result** in a two-tier store
(`cache.py`, stdlib only): **L1** in memory, LRU-bounded by entry count,
over **L2**, a SQLite file whose only purpose is to survive restarts —
reads check L1 then L2 (a disk hit is promoted back into L1 with its
original expiry), writes go to both. Every per-symbol key starts with the
symbol (`{SYMBOL}:{kind}…`), so everything cached for a symbol shares one
prefix — `GET /status/{symbol}` lists it; sector entries live under a
lower-case `sector:` prefix that no (upper-cased) symbol can produce — and
otherwise entries are keyed by exactly what was fetched:

| entry | key | fresh for (env var, default) |
|---|---|---|
| snapshot fields of `.info` (or of a sector screener quote) | `{SYMBOL}:info` | `MWL_SNAPSHOT_TTL_SECONDS` = 300 |
| insights fields of `.info` (+ `symbol`, `currency`, fetch time) | `{SYMBOL}:insights` | `MWL_INSIGHTS_TTL_SECONDS` = 86400 |
| chart window reaching today (rolling, or `referenceDate` = today) | `{SYMBOL}:chart:{interval}:{first_day}:{day_after}` | `MWL_OPEN_WINDOW_TTL_SECONDS` = 300 |
| chart window that ended before today (UTC) | same | `MWL_CLOSED_WINDOW_TTL_SECONDS` = 86400 |
| unknown symbol (`.info` `null` in both entries / empty window) | same keys | `MWL_NEGATIVE_TTL_SECONDS` = 600 |
| dash alias learned from a retry (`BRK.B` → `BRK-B`) | `{SYMBOL}:alias` | as a closed window |
| a sector's top 20 performers for one period and size band (one screener result) | `sector:{key}:top-performers:{period}:{region}:{minCap}:{maxCap}:{minPrice}` | until the next clock hour: `MWL_TOP_PERFORMERS_REFRESH_SECONDS` = 3600 |

Rules:

* **Same request, same answer, no call** while the entry is fresh. The
  window key is the exact `start/end` call `/historic` makes, so a
  `referenceDate` in the past is fetched once a day however often it is
  asked for; the rolling window's key includes today's date, so it
  refreshes every 5 minutes and rolls over at UTC midnight. Different
  periods are different windows — `WEEK` is not served from a cached
  `MONTH` (a possible follow-up).
* **One `.info` fetch, two entries.** `{SYMBOL}:info` (read by
  `/stock/{symbol}` and the watchlist view) and `{SYMBOL}:insights` (read
  by `/insights`) both come from `.info`. Whichever endpoint misses makes
  the fetch, and **every fetch rewrites both**, each with its own TTL — so
  the insights are renewed with every snapshot refresh for free, and
  outlive it (24 h vs 5 min) when nobody asks for the snapshot. Each
  entry keeps only the keys its endpoint reads (not the ~150 of the full
  `.info`). Both kinds share one single-flight lock per symbol, so a
  snapshot and an insights request missing together make one fetch. A
  new kind derived from `.info` is one line in `_INFO_KINDS`.
* **The snapshot has a second source: the sector screener.** When
  `/sector/{sector}/top-performers` calls the screener, it also writes
  `{SYMBOL}:info` for every stock it ranks — the same fields `.info`'s
  quote half gives, `sector` = the sector screened, the same 5-minute TTL
  — so `/stock/{symbol}` (and a watchlist) right after the list is a `HIT`
  at the **same price** as the list, for no call. `{SYMBOL}:insights` is
  left alone: analyst figures change at most daily and keep their own
  24 h TTL (`/insights` still fetches `.info` when its entry has
  expired). A quote lacking any field a snapshot needs (`currency`,
  `exchange`, `language`, `market`, a price, a name) is not seeded, so a
  seeded snapshot never has a `null` a fetched one would not. Only an
  actual screener call seeds; a cached list does not (that would put
  older prices back). `/status/{symbol}` shows the source (`info.source`).
* **Keys from earlier versions** (`snapshot:…`, `info:…`, `chart:…`,
  `alias:…`) are never read again; L2 sweeps them once they are past their
  stale allowance (within ~25 h), so an upgrade needs no migration — the
  first request per symbol after it is simply a miss.
* A **closed** window (ending before today, UTC — every exchange's
  session on that date is over) is kept for a day, not forever:
  `auto_adjust` rewrites the whole history after a dividend or split.
* **Unknown symbols are remembered** for 10 minutes so a client polling
  a typo cannot drain the budget (each attempt costs 2–4 calls).
* **Stale-if-error**: expired entries are kept for
  `MWL_STALE_MAX_AGE_SECONDS` (3600) past their expiry. When a refresh
  fails with `429` (our budget or Yahoo's limiter) or `502`, the expired
  entry is served with `X-Cache: STALE` instead of the error. Without
  one, the error surfaces as before. A fresh entry is always served, even
  with the budget at zero.
* **Restarts start warm**: L2 persists entries with their expiry, so a
  restarted process serves fresh entries fresh and expired ones at most
  as STALE — never revived as fresh. Promotion keeps the original clock.
* **Single-flight**: concurrent misses on one key make one upstream call;
  the others wait and hit.
* **`X-Cache`** on `/stock/{symbol}`, `/insights`, `/historic`, `GET`/`PUT /watchlist`,
  `/sector/{sector}/top-performers`
  (readable by the browser frontend: CORS `expose_headers` lists it and `Age`):
  `HIT` = everything from the cache, `MISS` = at least one live call,
  `STALE` = at least one expired entry served (it wins over `MISS`
  because "part of this may be old" is the signal that matters). Error
  responses carry no header. JSON bodies are identical whichever way.
* **Bounds**: L1 `MWL_CACHE_MAX_ENTRIES` (1024) entries, L2
  `MWL_DISK_CACHE_MAX_MB` (256) on disk in `MWL_CACHE_DIR`
  (`.cache/market_watch_cache.sqlite`) — least recently used evicted
  first in both. The largest entry, a `FIVE_YEAR` daily window, is
  ~100 KB. `GET /status` reports both tiers and the counters.
* **L2 never fails a request.** The disk tier is an optimisation: if its
  file cannot be opened the service runs memory-only (`l2.enabled:
  false` with the reason in `/status`); if an operation fails the
  request proceeds as a cache miss, the error is logged and counted
  (`l2.errors`), and after 3 consecutive failures the tier switches
  itself off. A file written by an earlier version of the cache (other
  schema) is detected and rebuilt on start-up.
* **Switches**: `MWL_DISK_CACHE_MAX_MB=0` runs L1 only;
  `MWL_CACHE_ENABLED=0` turns caching off altogether — every call is
  live, `X-Cache: BYPASS`, no file is opened.

The cache is per process (multiple workers each keep their own, like the
rate limiter); only L1 empties on a restart. `DELETE /cache` empties
both tiers on demand (see *Utility*).

## Symbols with dots

FastAPI/Starlette path parameters accept dots, so `/stock/SAP.DE/historic`
routes fine. Yahoo's own convention matters more:

* **Exchange suffixes use dots** — `SAP.DE`, `0700.HK`, `BARC.L`,
  `RELIANCE.NS` — and are passed through unchanged.
* **US share classes use a dash on Yahoo** — `BRK-B`, `BF-B` — while most
  people type `BRK.B`. When a dotted symbol returns nothing, the request is
  retried once with dots replaced by dashes (a second, budget-charged
  call). This applies to both endpoints - snapshot and historic go
  through the same retry - and fires whether yfinance signals "unknown symbol" with an empty frame (its
  default) or by raising (`yf.config.debug.hide_exceptions = False`). The
  `ticker` field echoes the symbol the client asked for; the `symbol` field
  shows Yahoo's canonical (dashed) form so the translation is visible.

## Tests

```
pip install -r requirements-dev.txt
pytest                                            # 534 offline tests, ~18s
LIVE_YF=1 pytest tests/test_live_yfinance.py -v   # 37 opt-in tests against real Yahoo
```

The offline suite does not depend on the machine's time zone or the time
of day: its "today" is the UTC date, like the service's (see
`tests/conftest.py: TODAY`).

The offline suite patches `yfinance.Ticker` with a fake backed by a
synthetic exchange (`tests/conftest.py: FakeMarket`): weekday sessions
09:30–16:00 minus a holiday and a 9-day closure, with daily and hourly
frames that are true aggregations of one price path (so the two bar
sizes agree exactly, including the partial running session), shaped like
the real library's frames (tz-aware `Date`/`Datetime` index, `int64`
Volume, `Dividends`/`Stock Splits` columns). `test_window_rule.py` covers
the window rule, `test_historic_endpoint.py` the records (OHLC per bar,
bin aggregation, NaN handling), `test_watchlist.py` the watchlist CRUD
(validation, snapshots per position, budget accounting, 404/409/422/429/502)
and its store (including persistence across a reopen), `test_users.py`
user registration, the per-user listing and the user store,
`test_insights_endpoint.py` the insights (shape, per-field nulls, `"none"`
and NaN as null, currencies, errors, `asOf` / `Age`, the two entries one
`.info` fetch writes and their TTLs, symbol-prefixed keys, CORS),
`test_symbol_status.py` `/status/{symbol}` (states, tiers, isolation
between symbols, no side effects), `test_sectors.py` `/sector` (the list,
no upstream call or budget, and agreement with yfinance's sector table
and screener values), `test_sector_top_performers.py` the top performers
(ranking, `limit`, sector spellings, the exact screener query for each
`period` and `market` — without them, the same query as before they
existed — rows contradicting the filters dropped and replaced, one call
per sector, period and market per clock hour, stale-if-error, 404/422/429/502, and the
`/stock/{symbol}` snapshots it seeds — equal to a `.info`-fetched one,
insights untouched, incomplete quotes skipped — against a fake
`yf.screen` that every offline test has installed), `test_cache.py` the cache (both tiers
with a fake clock, write-through / promotion / restart semantics, TTL
classes, negative entries, stale-if-error, the alias memo, `X-Cache` on
composite responses, single-flight under threads, read-only
`peek_prefix`, `/status`, `DELETE /cache`). The live tests need network
access and a handful of real requests.

## Layout

```
main.py            FastAPI app (+ /status, /status/{symbol}, DELETE /cache)
stock_router.py    the /stock endpoints (snapshot, insights, historic), all yfinance access (incl. the sector screener), the cache policy (keys, TTLs)
sector_router.py   GET /sector, GET /sector/{sector}/top-performers (the fetch and its cache policy are in stock_router.py)
sectors.py         the sector taxonomy (key + Yahoo display name), reference data shipped with the code
cache.py           TieredCache: L1 memory + L2 SQLite, TTL, stale retention, single-flight, read-only peek_prefix (stdlib only)
user_router.py     POST /user, GET /user/{id}/watchlists
user_store.py      UserStore interface + SqliteUserStore
watchlist_router.py  the /watchlist endpoints (CRUD; GET/PUT embed /stock snapshots)
watchlist_store.py   WatchlistStore interface + SqliteWatchlistStore
state_db.py        StateDatabase: the SQLite file (connection, lock, schema version) both stores share
stores.py          the state database and the two store singletons shared by the routers
rate_limit.py      SlidingWindowRateLimiter (stdlib only)
tests/             offline suite + opt-in live tests
prior-changes/     before/after notes per change round, oldest first:
                   insights-and-symbol-cache-changes.md (/insights, symbol-keyed cache, /status/{symbol}),
                   sectors-and-top-performers-changes.md (/sector, top performers, /stock seeding, sandbox setup),
                   top-performers-period-and-market-changes.md (period=today|last-year, market=small|mid|large|mid-large),
                   top-performers-before-after-analysis.md (features, bug fixes, LOC: v3.10.0 vs v3.11.0)
```
