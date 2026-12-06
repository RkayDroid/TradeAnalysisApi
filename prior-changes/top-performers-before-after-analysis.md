# Sector top performers — `period` and `market`: before and after analysis

| | |
|---|---|
| **Before** | `baseline` commit — API **v3.10.0** |
| **After** | working tree on top of `baseline` — API **v3.11.0** |
| **Status** | all tests pass **offline and live** (run by the maintainer against real Yahoo); the endpoints checked by hand and work as designed |
| **Companion** | `top-performers-period-and-market-changes.md` — the decisions, design alternatives and per-step history |

All figures below were measured from the repository (`git diff --numstat`,
`wc -l`, `radon raw`, an AST comparison of both versions, and `pytest
--collect-only`), not estimated.

---

## 1. At a glance

| | Before (v3.10.0) | After (v3.11.0) |
|---|---|---|
| Top-performers ranking | today's session change only | today's session change **or** the 52-week change (`period`) |
| Who competes | one fixed universe: US, market cap ≥ $2B, price ≥ $5 | **4 universes** (`market`): `small` $300M–$2B, `mid` $2B–$10B, `large` ≥ $10B, `mid-large` ≥ $2B (default = the old universe) |
| Query parameters | `limit` | `limit`, **`period`**, **`market`** (both optional, case-insensitive, `422` if unknown) |
| Response | `sector, region, filters{minMarketCap, minPrice}, asOf, nextRefreshAt, count, performers` | **+** `period`, `market`, `rankedBy`, `filters.maxMarketCap`; each row **+** `fiftyTwoWeekChangePercent` |
| Rows agree with `filters` | not guaranteed (Yahoo filters on its own figures) | **guaranteed** — contradicting rows dropped, next best fill in |
| Breaking changes | — | **none**: no parameters = the previous list (section 4) |
| Yahoo requests per refresh | 1 per sector | 1 per sector × period × market |
| Max Yahoo calls / hour (everything polled) | ≤ 11 (0.6 % of the budget) | ≤ 88 (4.9 %); the default alone still ≤ 11 |
| Rows asked of Yahoo per call | 20 | 50 (20 kept) |
| Cache entries per sector | 1 | up to 8 (2 periods × 4 markets) |
| Offline tests | **438** passed (+1 skipped) | **481** passed (+1 skipped) |
| Live (opt-in) tests | 32 | **37** — all passing |
| Top-performers tests | 45 functions / 69 cases | **64** functions / **112** cases |
| Offline suite outside UTC / at the DST change | **3 failures** evenings in e.g. India; **147 errors** in the repeated DST hour | **passes** (56 time-zone × time runs) |
| Production Python (`wc -l`) | 1,711 (the 3 changed files) | 1,894 (**+183**) |
| Test Python (`wc -l`) | 1,386 (the 3 changed files) | 1,752 (**+366**) |
| README (`wc -l`) | 803 | 891 (**+88**) |

---

## 2. Features implemented

| # | Feature | Before | After |
|---|---|---|---|
| F1 | **`period` parameter** | — | `today` (default): sorted by Yahoo's `percentchange`, ranked on `changePercent`. `last-year`: sorted by `fiftytwowkpercentchange`, ranked on `fiftyTwoWeekChangePercent` — Yahoo's own 52-week figure (accepted: may differ slightly from `/historic`'s dividend-adjusted closes). Verified live: Yahoo sorts by it, the field name and percent units are right |
| F2 | **`market` parameter** | fixed `intradaymarketcap >= $2B` | `small` / `mid` / `large` as `gte` + `lt` bands (never overlapping) and `mid-large` (≥ $2B), the **default** — so existing clients are unaffected. `mid-large` is its own ranking, not a merge |
| F3 | **Self-describing response** | — | `period`, `market` (defaults applied), `rankedBy` (which row field the rank is based on), `filters.maxMarketCap` (exclusive, `null` = none). Every row carries **both** figures under their own names (`changePercent`, `fiftyTwoWeekChangePercent`) whatever the period |
| F4 | **Rows agree with `filters`** | a row could show a `marketCap` / `price` outside the filters shown | Yahoo is asked for 50 rows (one request); rows whose own `marketCap` is outside the band or `price` < $5 are dropped; best 20 kept, so a dropped row is replaced, not left as a gap. Missing values are not contradictions |
| F5 | **Validation and docs** | `limit` 1–20 validated | `period` / `market` validated as enums, case-insensitive and trimmed (`LAST-YEAR`, ` Mid `), `422` **before any upstream call**; `/docs` (OpenAPI) lists the allowed values and defaults |
| F6 | **Caching and seeding per combination** | 1 entry per sector, hourly | 1 entry per sector × period × market, each on the clock hour with stale-if-error; every combination seeds `/stock/{symbol}` for the rows it serves (dropped rows are not seeded) |

### The request to Yahoo, before and after

| Call | Before | After |
|---|---|---|
| `/sector/technology/top-performers` | `sector=Technology, region=us, cap>=2B, price>=5; sort percentchange DESC; size 20` | same query; `size 50` (then 20 kept) |
| `...?market=small` | — | `cap>=300M AND cap<2B` |
| `...?market=mid` | — | `cap>=2B AND cap<10B` |
| `...?market=large` | — | `cap>=10B` |
| `...?period=last-year` | — | `sort fiftytwowkpercentchange DESC` |

### The response, before and after (`GET /sector/technology/top-performers?limit=1`)

Before:

```json
{"sector": {"key": "technology", "name": "Technology"}, "region": "us",
 "filters": {"minMarketCap": 2000000000, "minPrice": 5},
 "asOf": "2026-11-16T15:00:04Z", "nextRefreshAt": "2026-11-16T16:00:00Z", "count": 1,
 "performers": [{"rank": 1, "symbol": "XYZ", "name": "Xyz Corp", "price": 51.2, "change": 4.1,
   "changePercent": 8.7, "previousClose": 47.1, "marketCap": 12000000000, "volume": 8100000,
   "currency": "USD", "exchange": "NMS", "marketState": "REGULAR", "marketTime": "2026-11-16T14:59:58Z"}]}
```

After (same call — every previous field has the same value; new fields marked ▲):

```json
{"sector": {"key": "technology", "name": "Technology"},
 "period": "today", "market": "mid-large", "rankedBy": "changePercent",            ▲
 "region": "us",
 "filters": {"minMarketCap": 2000000000, "maxMarketCap": null, "minPrice": 5},      ▲ maxMarketCap
 "asOf": "2026-11-16T15:00:04Z", "nextRefreshAt": "2026-11-16T16:00:00Z", "count": 1,
 "performers": [{"rank": 1, "symbol": "XYZ", "name": "Xyz Corp", "price": 51.2, "change": 4.1,
   "changePercent": 8.7, "previousClose": 47.1,
   "fiftyTwoWeekChangePercent": 63.2,                                                ▲
   "marketCap": 12000000000, "volume": 8100000,
   "currency": "USD", "exchange": "NMS", "marketState": "REGULAR", "marketTime": "2026-11-16T14:59:58Z"}]}
```

---

## 3. Bug fixes

| # | Bug | Found by | Origin | Impact before the fix | Root cause | Fix | Guarded by |
|---|---|---|---|---|---|---|---|
| B1 | **Rows contradicting the filters shown** — a `market=small` list (`maxMarketCap` $2B) served a stock with `marketCap` **$8,848,545,792** | the new live test `test_live_top_performers_by_market_cap[small]`, maintainer's run | the mechanism is **pre-existing**: v3.10.0's list could equally serve a row quoted under $2B or $5 (not observed); surfaced by the new bands | clients shown a row that contradicts its own `filters` | Yahoo's screener filters on **its** figures (`intradaymarketcap`, `intradayprice`), which for some stocks (several share classes / ADRs) disagree with the quote served | `_within_filters` drops contradicting rows; `TOP_PERFORMERS_FETCH_SIZE` = 50 so the next best fill in; still 1 request | 8 offline cases (incl. the live $8.8B value), exact-bound live tests, 7 mutations |
| B2 | **Offline tests fail outside UTC** — `test_rolling_call_asks_up_to_utc_tomorrow`, `test_lookback_is_clamped_to_the_hourly_retention_horizon`, `test_tomorrow_utc_is_accepted_for_exchanges_ahead_of_utc` | maintainer's report ("errors offline and live"), reproduced by running the suite under other time zones | **pre-existing** (fails on `baseline`) | 3 failures whenever the local date ≠ the UTC date: every evening from 18:30 in India, 16:00/17:00 in California, mornings in New Zealand — in offline runs and in live runs of the whole suite | `tests/conftest.py`: `TODAY = date.today()` (local) while the service's "today" is the UTC date | `TODAY = datetime.now(timezone.utc).date()` | 56-run time-zone × time matrix |
| B3 | **147 test errors during the repeated hour when US DST ends** (`ValueError: Cannot infer dst time`) | found while reproducing B2 | **pre-existing** (fails on `baseline`) | every test using the fake market errors for that hour, once a year | `make_market` / `FakeMarket._bars` floored a New York **local** timestamp, ambiguous in that hour | floor in UTC, then convert (same result at any other time). The service itself floors no local time | the November and March DST moments in the matrix |
| B4 | A new live test computed its one-year start from the local date | review while fixing B2 | introduced in this work, fixed before release | none in practice (±1 day in a tolerance check); inconsistent with every other live test | `date.today()` | UTC date | — |

### Caught during development (never released)

| Issue | How caught | Resolution |
|---|---|---|
| The first draft defaulted `market` to `large` (≥ $10B): a silent change of what existing clients get | design review with the maintainer | new `mid-large` value (≥ $2B) as the default (decision A) |
| Test stocks planted with a $5B cap in `small` / `large` lists | the B1 filter dropped them — the tests were wrong, not the code | each test stock given a cap inside its band |

---

## 4. Compatibility

* **A call without `period` / `market`** sends Yahoo the v3.10.0 query
  (`size` 50 instead of 20) and returns the same stocks in the same order,
  every previous field with the same value — except rows that contradicted
  their own filters (B1), now replaced by the next best. Asserted by
  `test_without_period_or_market_the_screener_call_is_the_previous_one`
  and `test_without_parameters_every_previous_field_keeps_its_value`.
* **The body only gains fields**; no field was removed, renamed or changed
  in meaning.
* **Cache keys changed format** (period and cap band added): v3.10.0
  entries are never read again and age out; the first request per sector
  after the upgrade is a `MISS`. No migration, no schema change, no new
  setting.
* **Removed internals** (not part of the API): `TOP_PERFORMERS_MIN_MARKET_CAP`
  and `_SESSION_CHANGE_SORT_FIELD`, replaced by the
  `TOP_PERFORMERS_MARKET_CAPS` and `TOP_PERFORMERS_RANKINGS` tables.

---

## 5. Lines of code

### 5.1 Per file (`wc -l`, and `git diff --numstat` against `baseline`)

| File | Before | After | Net | Lines added | Lines removed |
|---|---:|---:|---:|---:|---:|
| `stock_router.py` | 1,461 | 1,590 | +129 | 171 | 42 |
| `sector_router.py` | 133 | 186 | +53 | 81 | 28 |
| `main.py` | 117 | 118 | +1 | 5 | 4 |
| **Production total** | **1,711** | **1,894** | **+183** | **257** | **74** |
| `tests/test_sector_top_performers.py` | 608 | 902 | +294 | 302 | 8 |
| `tests/test_live_yfinance.py` | 398 | 462 | +64 | 65 | 1 |
| `tests/conftest.py` | 380 | 388 | +8 | 11 | 3 |
| **Tests total** | **1,386** | **1,752** | **+366** | **378** | **12** |
| `README.md` | 803 | 891 | +88 | 121 | 33 |
| `prior-changes/top-performers-period-and-market-changes.md` | — | 324 | +324 | 324 | 0 |
| **Documentation total** (excluding this file) | **803** | **1,215** | **+412** | **445** | **33** |
| **Grand total** | **3,900** | **4,861** | **+961** | **1,080** | **119** |

Unchanged: `cache.py`, `rate_limit.py`, `sectors.py`, `state_db.py`,
`stores.py`, the user and watchlist modules, and every other test file.

### 5.2 What the Python lines are (`radon raw`, the 6 changed files)

| File | Source lines (SLOC) | Logical lines | Comment lines | Docstring lines | Blank |
|---|---:|---:|---:|---:|---:|
| `stock_router.py` | 696 → 752 (+56) | 609 → 664 (+55) | 180 → 199 (+19) | 371 → 404 (+33) | 219 → 240 (+21) |
| `sector_router.py` | 46 → 74 (+28) | 25 → 26 (+1) | 0 → 0 | 70 → 95 (+25) | 17 → 17 |
| `main.py` | 57 → 58 (+1) | 33 → 33 | 7 → 7 | 39 → 39 | 19 → 19 |
| `tests/test_sector_top_performers.py` | 396 → 598 (+202) | 391 → 555 (+164) | 35 → 55 (+20) | 2 → 4 (+2) | 186 → 261 (+75) |
| `tests/test_live_yfinance.py` | 253 → 290 (+37) | 263 → 303 (+40) | 30 → 32 (+2) | 29 → 40 (+11) | 99 → 113 (+14) |
| `tests/conftest.py` | 229 → 229 | 225 → 225 | 21 → 29 (+8) | 61 → 61 | 72 → 72 |
| **Total** | **1,677 → 2,001 (+324)** | **1,546 → 1,806 (+260)** | **273 → 322 (+49)** | **572 → 643 (+71)** | **612 → 722 (+110)** |

Production code grew by **85 source lines** (+56 + 28 + 1), documented by
77 comment/docstring lines; the tests by **239 source lines** — about
**2.8 lines of test per line of production code**. The `conftest.py` fixes
(B2, B3) changed 3 statements and added only comments.

### 5.3 Symbols (AST comparison)

| File | Added | Changed | Removed |
|---|---|---|---|
| `stock_router.py` | `_LowerCaseChoice`, `PerformancePeriod`, `MarketCap`, `CapRange`, `Ranking` (classes); `_top_performers_query`, `_within_filters` (functions); `DEFAULT_PERFORMANCE_PERIOD`, `DEFAULT_MARKET_CAP`, `TOP_PERFORMERS_MARKET_CAPS`, `TOP_PERFORMERS_RANKINGS`, `TOP_PERFORMERS_FETCH_SIZE` (constants) — **12** | `fetch_top_performers`, `_top_performers_key`, `_best_first`, `_PERFORMER_FIELDS` — **4** | `TOP_PERFORMERS_MIN_MARKET_CAP`, `_SESSION_CHANGE_SORT_FIELD` — **2** |
| `sector_router.py` | — | `get_top_performers` | — |
| `main.py` | — | version and description only | — |
| `tests/conftest.py` | — | `TODAY`, `FakeMarket` (`_bars`), `make_market` | — |
| `tests/test_sector_top_performers.py` | **19** test functions, 6 test tables (`PRE_PARAMETER_REQUEST`, `CAP_FILTERS`, `FILTERS`, `MARKETS`, `SORT_FIELDS`, `RANKED_BY`) | `quote` (helper), `test_body_and_record_shape`, `test_missing_or_nan_change_ranks_last_and_is_null`, `test_the_screener_call` | — |
| `tests/test_live_yfinance.py` | `test_live_top_performers_by_market_cap`, `test_live_last_year_field_units_and_ranking`, `test_live_screener_really_sorts_by_the_52_week_change` | `test_live_sector_top_performers` | — |

---

## 6. Tests

### 6.1 Counts (`pytest --collect-only`)

| File | Before | After |
|---|---:|---:|
| `test_sector_top_performers.py` | 69 | **112** (+43) |
| `test_live_yfinance.py` (opt-in, live) | 32 | **37** (+5) |
| every other file (cache, historic, insights, snapshot, status, sectors, users, watchlist, window rule, rate limit, dotted tickers) | 370 | 370 |
| **Offline passed** | **438** (+1 skipped) | **481** (+1 skipped) |
| **Live** | 32 | **37**, all passing against real Yahoo |

### 6.2 What the new tests cover

| Area | Tests |
|---|---|
| Compatibility | the default request is the v3.10.0 request (`size` aside); explicit defaults hit the same cache entry; every previous field keeps its value |
| Request to Yahoo | exact query and sort field for all 2 × 4 `period` × `market` combinations; bands contiguous, `mid-large` = mid's floor to large's ceiling |
| Ranking | `last-year` ranks on the 52-week figure, `today` on the session change, on the same data; null / NaN ranks last |
| Validation | defaults; case-insensitive values; 10 unknown values → `422` with no upstream call and no budget spent |
| Caching and seeding | 8 combinations = 8 requests then 8 hits; each combination keeps its own rows; `last-year` seeds `/stock/{symbol}`; dropped rows are not seeded |
| Filters guarantee (B1) | out-of-band caps dropped in every band (incl. the live $8,848,545,792), edges kept, price floor, missing values kept, the next best fill in up to 20 |
| OpenAPI | `/docs` lists the values and defaults |
| Live | bands honoured exactly (`small` / `mid` / `large`); 52-week sort done by Yahoo; field name and percent units (against a year of closes) |

### 6.3 How the tests were checked

* **Mutation testing** — 15 deliberate breaks, **all caught** (1–11 tests
  failing each): default back to `large`; `mid-large` capped at $10B or
  floored at $10B; `last-year` sorted by `percentchange`; upper bound not
  sent; `last-year` ranked locally on today's change; cap band or period
  missing from the cache key; no local filter; only 20 rows asked; filter
  applied after the top-20 cut; missing cap treated as a contradiction;
  lower bound, inclusive upper bound or price floor not checked.
* **Environment matrix** — the offline suite passes under **7 time zones ×
  8 moments** (56 runs: four times of day, 20:30 and 23:00 UTC, both DST
  changes, New Year); before B2/B3 it failed or errored in some of them.
  Also passing: in random order (3 seeds), file by file, from other
  working directories, at the dependency floors (yfinance 0.2.54,
  FastAPI 0.110, pandas 2.1). No syntax newer than Python 3.7.
* **End to end** — through yfinance's real request-building code with
  only the HTTP layer stubbed, for all 8 combinations.

---

## 7. Operational impact

| | Before | After |
|---|---|---|
| Yahoo calls per hour, worst case | 11 | 88 (4.9 % of the 1,800 budget) |
| Yahoo calls per hour, default traffic only | 11 | 11 |
| Quotes per screener answer | 20 | up to 50 (only 20 cached) |
| Cache entries under `sector:` | ≤ 11 | ≤ 88 (each ≤ 20 rows) |
| `/stock/{symbol}` snapshots seeded per call | ≤ 20 | ≤ 20 (only served rows) |
| New settings / migrations | — | none |

---

## 8. Known limitations and follow-ups

| Item | Note |
|---|---|
| Band-edge stocks | a stock right at a band edge whose screener and quote figures fall on opposite sides of it appears in neither band (rare; a tolerance would serve rows contradicting the filters) |
| Small-cap noise | no trading-volume floor (Yahoo's own "day gainers" screen has one) |
| Pre-open refresh | refresh is on the UTC clock hour: a list fetched 9:00–9:30 ET shows the previous session until 10:00 ET (pre-existing, all periods) |
| yfinance 1.7 also sends `count: 25` | Yahoo honours `size` for custom queries per yfinance's docs; with 25 the spare rows would be 5 instead of 30 — not measured |
| Week / month rankings | not offered: Yahoo's screener has no such return for stocks; would need per-stock history (≈ 1 call per stock per day) — deferred (maintainer: not likely needed) |
