# Top performers: `period` and `market` query parameters — change summary

| | |
|---|---|
| **Scope** | `GET /sector/{sector}/top-performers` gains two optional query parameters, passed to Yahoo's screener: `period` (`today` \| `last-year`, default `today`) and `market` (`small` \| `mid` \| `large` \| `mid-large`, default `mid-large`) |
| **API version** | 3.10.0 → **3.11.0** (additive: no breaking change) |
| **Tests** | 438 → **481** offline tests passing (+43); 32 → **37** opt-in live tests (+5), **all passing against real Yahoo** (run by the maintainer; the first run found one real data issue, fixed in section 13) |
| **Lines (wc -l)** | production `.py` +183 (`stock_router.py` 1461 → 1590, `sector_router.py` 133 → 186, `main.py` 117 → 118); tests +366 (incl. `conftest.py` +8, section 12); README 803 → 891. Full breakdown: `top-performers-before-after-analysis.md` |
| **Unchanged** | the request, and every field value, of a call **without** the new parameters; `/sector`, `/stock/...`, watchlists, users, the rate limiter, `cache.py`, both SQLite schemas; seeding of `/stock/{symbol}` (now from every period and band) |

---

## 1. The use case

> Add optional query parameters to the top performers API: `period`
> (`today`, `last-year`; default `today`) and `market` (`small`, `mid`,
> `large`), and pass them on to the yfinance call.

Before building, the design options were laid out and decided with the
maintainer (section 2). The first draft defaulted `market` to `large`,
which would have changed what existing clients get; the default was then
changed to a non-breaking one.

---

## 2. Decisions

| # | Question | Options weighed | Decision |
|---|---|---|---|
| 1 | Will week / month (or other) rankings follow soon? | — | **Not likely.** So the cheap design stands: **one screener call per sector × period × market**, Yahoo does the ranking. The alternative — list the whole universe and rank locally from per-stock history (≈ 1 chart call per stock per day, a paced background job) — only pays off if more periods are coming |
| 2 | `last-year` source | Yahoo's 52-week change (1 call); Yahoo's ranking + our own figures for the 20 rows shown (1 + 20 calls); our own ranking from history (≈ N calls) | **Yahoo's 52-week change**, accepted although it may differ slightly from `/historic`'s dividend-adjusted closes; documented in the README, the route and the code |
| 3 | API shape | named query parameters; period in the path; numeric cap bounds from the client | **Named query parameters** (as requested): a bounded set of values keeps the number of cache entries and Yahoo calls bounded |
| 4 | Default `market` | A: a new value for the old universe, as the default; B: `large` (breaking); C: A now, `large` later | **A — `mid-large` (≥ $2B), the default.** A call without `market` sends Yahoo the query it sent before (now asking for 50 rows, section 13), so existing clients get the same list. The three bands are opt-in |
| 5 | Row shape | 1: both figures as named fields + top-level `rankedBy`; 2: one uniform `performance` object holding the ranked figure | **1 — named fields.** A field always means the same thing, no duplicated values, both figures available for either ranking; option 2's advantage (no new fields per new period) is moot given decision 1 |
| 6 | Starting point | revert the first draft, keep it | **Keep it**, and change it per decisions 4 and 5 |
| — | Band edges | `btwn` (inclusiveness undocumented); `gte` + `lt` | **`gte` + `lt`**: a stock at exactly $2B or $10B is in one band only |
| — | Refresh of `last-year` | hourly like `today`; daily | **Hourly**, like `today` (one code path; the figure moves with the price) |
| — | Rows whose own values contradict the filters (found live, section 13) | loosen the live test; serve them; drop them (fewer rows); drop them and ask Yahoo for more rows | **Drop and over-fetch**: Yahoo is asked for 50 rows (one request still), contradicting rows dropped, best 20 kept |

---

## 3. What is sent to Yahoo

One `yf.screen` request per (sector, period, market), refreshed on the
clock hour:

| parameter | value | screener request |
|---|---|---|
| `period` | `today` (default) | `sortField=percentchange`, DESC — unchanged |
| | `last-year` | `sortField=fiftytwowkpercentchange`, DESC |
| `market` | `small` | `intradaymarketcap >= 300,000,000` AND `< 2,000,000,000` |
| | `mid` | `intradaymarketcap >= 2,000,000,000` AND `< 10,000,000,000` |
| | `large` | `intradaymarketcap >= 10,000,000,000` |
| | `mid-large` (default) | `intradaymarketcap >= 2,000,000,000` — the pre-change filter |

Sector (display name), `region = us` and `intradayprice >= 5` are
unchanged; `size` is now 50 (was 20), of which the best 20 rows that agree
with the filters are kept (section 13). `mid-large` is its own ranking — one list across mid and
large caps — not `mid` and `large` merged.

---

## 4. Before and after

### Before (v3.10.0)

```
GET /sector/{sector}/top-performers?limit=
      └─► yf.screen(sector, us, cap >= $2B, price >= $5; sort percentchange)
          cache: sector:{key}:top-performers:us:2000000000:5
```

### After (v3.11.0)

```
GET /sector/{sector}/top-performers?limit=&period=today|last-year&market=small|mid|large|mid-large
      └─► yf.screen(sector, us, cap band, price >= $5; sort by the period's field)
          cache: sector:{key}:top-performers:{period}:us:{minCap}:{maxCap|none}:5
          (no period / market  ==  today + mid-large  ==  the v3.10.0 query, asking for 50 rows)
          rows whose own marketCap / price contradict the filters dropped, best 20 kept
```

### Response

Additive only. New top-level fields `period`, `market`, `rankedBy`
(`changePercent` for `today`, `fiftyTwoWeekChangePercent` for
`last-year`) and `filters.maxMarketCap` (exclusive; `null` = no upper
bound); every row gains `fiftyTwoWeekChangePercent` (percent), for both
periods. Rows are re-sorted locally on `rankedBy`; a null value ranks
last. An unknown `period` / `market` is `422` before any upstream call;
both are case-insensitive and trimmed, like `{sector}`.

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

---

## 5. Compatibility

* **A request without `period` / `market` gets the list it got before**:
  the same screener query (asserted against the v3.10.0 request, with
  `size` 50 instead of 20), so the same stocks in the same order —
  except rows whose own `marketCap` (< $2B) or `price` (< $5)
  contradicted the filters, which are no longer served and are replaced
  by the next best (a bug fix, section 13). Every field it returned
  before has the same value. The body only gains fields (`period`,
  `market`, `rankedBy`, `filters.maxMarketCap`, each row's
  `fiftyTwoWeekChangePercent`).
* **Cache keys changed format** (period and upper cap bound added).
  Entries written by v3.10.0 are never read again and age out of both
  tiers (within the hour plus the stale allowance for L1; by LRU for
  L2). The first request per sector after the upgrade is a `MISS`.
* No migration; no change to either SQLite file's schema; no new setting.

---

## 6. Cost

≤ 1 screener call per sector × period × market per hour. Every
combination polled continuously: 11 × 2 × 4 = **≤ 88 calls/hour (4.9 %
of the 1800 budget)**; the default alone, as before, ≤ 11. Each call
still seeds the `/stock/{symbol}` snapshot of the ≤ 20 stocks it ranks,
at no extra cost.

---

## 7. Assumptions checked against real Yahoo

Yahoo was not reachable from the sandbox, so these came from yfinance's
screener field list and Yahoo's quote format; the maintainer ran the
live tests:

| Assumption | Live test | Result |
|---|---|---|
| The screener accepts `fiftytwowkpercentchange` as a **sort** field | `test_live_screener_really_sorts_by_the_52_week_change` (top 20 descending all beat the bottom 20 ascending) | **passed** |
| Quotes carry it as **`fiftyTwoWeekChangePercent`**, in **percent** | `test_live_last_year_field_units_and_ranking` (checked against one year of closes) | **passed** |
| The `lt` bound on `intradaymarketcap` is honoured | `test_live_top_performers_by_market_cap[small\|mid\|large]` | `mid`, `large` **passed**; `small` **failed** — a row quoted at $8.8B: Yahoo honours the bound on *its* figure, which disagreed with the quote. Fixed in section 13; **passing** since |
| The default list (`mid-large`) is within its filters | `test_live_sector_top_performers` | **passed** |

```
LIVE_YF=1 pytest tests/test_live_yfinance.py -v -k "top_performers or last_year or 52_week"   # ~8 real requests
```

---

## 8. Tests

### New and changed (`tests/test_sector_top_performers.py`: 45 → 64 test functions, 69 → 112 cases)

| Test | Checks |
|---|---|
| `test_without_period_or_market_the_screener_call_is_the_previous_one` | the default request equals the **v3.10.0 request** except `size` 50 |
| `test_the_explicit_defaults_are_the_same_request_and_the_same_cache_entry` | `period=today&market=mid-large` is a HIT on the implicit default |
| `test_without_parameters_every_previous_field_keeps_its_value` | previous top-level and row fields present, same values; only the new fields added |
| `test_period_and_market_are_passed_to_the_screener` (2 × 4) | exact query, sort field, `filters`, `period` / `market` / `rankedBy` per combination |
| `test_the_size_bands_do_not_overlap_and_mid_large_spans_mid_and_large` | contiguous bands; `mid-large` = mid's floor to large's ceiling; every accepted value has a band |
| `test_last_year_is_ranked_by_the_52_week_change`, `test_today_is_still_ranked_by_the_session_change` | the two rankings disagree on the same data, each ranks by its own field |
| `test_last_year_missing_or_nan_52_week_change_ranks_last_and_is_null` | null handling |
| `test_period_and_market_defaults_and_case_insensitivity` | defaults; `LAST-YEAR`, `Mid-Large`, ` Small ` |
| `test_unknown_period_or_market_is_422_before_any_call` | `week`, `month`, `last_year`, `micro`, `mega`, `medium`, `mid_large`, `all`, empty: no call, no budget |
| `test_each_period_and_market_is_fetched_and_cached_separately` | 8 combinations = 8 different requests, then 8 HITs |
| `test_a_cached_period_and_market_is_served_its_own_rows` | `mid`, `large`, `mid-large` each keep their own rows (not a merge) |
| `test_a_last_year_fetch_seeds_the_snapshot_too` | `/stock/{symbol}` HIT after a `last-year` / `small` list |
| `test_openapi_lists_the_allowed_values` | `/docs` lists the values and defaults |
| `test_rows_whose_market_cap_is_outside_the_band_are_dropped` (× 4 bands) | below the floor, at the (exclusive) ceiling and far above it dropped — incl. the live $8,848,545,792 "small cap"; edges kept; ranks contiguous |
| `test_rows_priced_below_the_floor_are_dropped`, `test_a_missing_market_cap_or_price_is_not_a_contradiction` | the price floor; null / NaN values kept |
| `test_dropped_rows_are_replaced_by_the_next_best_up_to_twenty`, `test_dropped_rows_are_not_seeded` | the over-fetch fills the list; a dropped row does not seed `/stock/{symbol}` |
| `test_body_and_record_shape`, `test_missing_or_nan_change_ranks_last_and_is_null` | updated: the new fields |
| `test_the_screener_call` | now for `market=large` |

`tests/test_live_yfinance.py`: the default test expects `mid-large`
(≥ $2B); 5 new live cases (section 7). Since section 13 the band and
price checks are exact (no ±10 % tolerance): the service guarantees them.

### Mutation check

Each deliberate break fails at least one test:

| Deliberate break | Tests failing |
|---|---:|
| default `market` back to `large` (breaking) | 8 |
| `mid-large` capped at $10B (= `mid`) | 8 |
| `mid-large` floor at $10B (= `large`) | 9 |
| `last-year` sorted upstream by `percentchange` | 7 |
| upper cap bound not sent | 5 |
| `last-year` re-sorted locally on today's change | 2 |
| cap band missing from the cache key | 2 |
| period missing from the cache key | 1 |
| no local filter on the served values (section 13) | 7 |
| only 20 rows asked of Yahoo (no over-fetch) | 11 |
| filter applied after the top-20 cut (gaps instead of the next best) | 1 |
| a missing `marketCap` treated as a contradiction | 3 |
| lower bound / upper bound (inclusive) / price floor not checked | 4 / 2 / 1 |

---

## 9. Files

| File | Change |
|---|---|
| `stock_router.py` | `PerformancePeriod`, `MarketCap` (case-insensitive enums), `CapRange`, `Ranking`, `TOP_PERFORMERS_MARKET_CAPS`, `TOP_PERFORMERS_RANKINGS`, defaults (`today`, `mid-large`); `_top_performers_query`; cache key with period and cap band; `fetch_top_performers(..., period, market)`; `_best_first` ranks on the period's field; rows gain `fiftyTwoWeekChangePercent`. `TOP_PERFORMERS_MIN_MARKET_CAP` and `_SESSION_CHANGE_SORT_FIELD` removed (replaced by the two tables) |
| `sector_router.py` | `period` and `market` query parameters; response `period`, `market`, `rankedBy`, `filters.maxMarketCap`; docstring |
| `main.py` | version 3.11.0, description |
| `README.md` | endpoint section (parameters, both examples, fields, row shape, compatibility), cost and cache tables, test counts, layout |
| `tests/test_sector_top_performers.py`, `tests/test_live_yfinance.py` | section 8 |

---

## 10. Verification performed

* Offline suite: **481 passed, 38 skipped** (37 live + 1 pre-existing),
  yfinance 1.7.0, FastAPI 0.162.
* Through yfinance's real request-building code with only the HTTP
  layer stubbed: the JSON body POSTed for each `period` / `market`
  combination is the one in section 3.
* Live tests: run by the maintainer (section 7); after section 13, **all
  passing** offline and live, and the endpoints checked by hand.

## 11. Follow-ups (not done)

* A trading-volume floor for `small` (Yahoo's own "day gainers" screen
  also requires one); small-cap lists may be noisier.
* The refresh is on the UTC clock hour: a list fetched between 9:00 and
  9:30 ET still shows the previous session until 10:00 ET (pre-existing,
  all periods).

---

## 12. Test fixes (follow-up): failures outside UTC and at the DST change

Reported: errors running the tests, offline and live. Neither cause was
in the top-performers work — both are in `tests/conftest.py` and also
fail on the `baseline` commit — but both are real:

| Symptom | Cause | Fix |
|---|---|---|
| 3 failures in `test_window_rule.py` (`test_rolling_call_asks_up_to_utc_tomorrow`, `test_lookback_is_clamped_to_the_hourly_retention_horizon`, `test_tomorrow_utc_is_accepted_for_exchanges_ahead_of_utc`) whenever the machine's local date differs from the UTC date — e.g. every evening from 18:30 in India, from 16:00/17:00 in California, every morning in New Zealand. They also show up in a live run, which runs the offline tests too if it is the whole suite | the tests' `TODAY` was `date.today()`, the **local** date, while the service's "today" is the **UTC** date (`stock_router._today_utc`): the expected dates were a day off | `TODAY = datetime.now(timezone.utc).date()` |
| 147 errors (every test using the fake market) during the repeated hour when US daylight saving time ends (`ValueError: Cannot infer dst time`) | `make_market` and `FakeMarket._bars` floored a **New York local** timestamp, which is ambiguous in that hour | floor in UTC, then convert (same result at any other time); the service itself floors no local time |

Also: the new live test's one-year history start uses the UTC date like
every other live test, and a quote without `marketCap` now fails the
size-band live test with a clear message instead of a `TypeError`.

Verification: the offline suite (473 passed at the time; 481 since section 13) under 7 time zones (UTC,
India, California, New York, Hawaii, Japan, New Zealand) × 8 moments
(four times of day, 20:30 and 23:00 UTC, the November and March DST
changes, New Year) — 56 runs, all green; before the fix, e.g. India at
20:30 UTC failed 3 tests and the November DST hour errored 147. Also
green: in random order (`pytest-randomly`, 3 seeds), file by file, from
the parent directory and from `tests/`, and at the dependency floors
(yfinance 0.2.54, FastAPI 0.110, pandas 2.1). No syntax newer than
Python 3.7 (`vermin`). The live tests could not be run (no network in
the sandbox).

---

## 13. Live finding: screener and quote disagree on market cap (follow-up)

The maintainer's live run of the top-performers tests: **5 passed, 1
failed** — `test_live_top_performers_by_market_cap[small]`:

```
AssertionError: {'change': 1.28, 'changePercent': 4.03149, 'currency': 'USD', 'exchange': 'NGM', ...}
assert (2000000000 is None or 8848545792 < (2000000000 * 1.1))
```

**What it means.** The request for small caps (`intradaymarketcap <
$2B`) returned a stock whose quoted `marketCap` is **$8.85B**. The
`lt` bound works (`mid` and `large` passed): for this stock Yahoo's
screener figure and its quote figure disagree — typical of companies
with several share classes or ADRs, where one figure counts only the
listed shares. The response said `maxMarketCap: 2000000000` next to a
row with `marketCap: 8848545792` — it contradicted itself. The same
could happen in any band, the default included (a `mid-large` row
quoted under $2B), and for the price floor.

**Fix.** Yahoo still selects (same query), the service checks:

1. Yahoo is asked for `TOP_PERFORMERS_FETCH_SIZE` = **50** rows instead
   of 20 — still one request (Yahoo allows 250; yfinance 0.2.54 and
   1.7.0 both send it as `size`).
2. Rows whose own `marketCap` is outside [`minMarketCap`,
   `maxMarketCap`) or whose `price` is below `minPrice` are dropped
   (`_within_filters`). A missing value is not a contradiction.
3. The best 20 of the rest are ranked and kept (and only those seed
   `/stock/{symbol}`), so a dropped row is replaced by the next best.

**Trade-offs.**
* The default request differs from v3.10.0 in `size` only; its list
  differs only by the contradicting rows (a bug fix).
* A stock right at a band edge whose two figures fall on opposite sides
  of it appears in neither band. Rare, and the alternative (a tolerance)
  would serve rows contradicting the `filters` shown.
* Fewer than 20 rows only if more than 30 of the 50 contradict the
  filters.
* Each cached entry still holds at most 20 rows; the 50-row answer is
  not kept.

**Tests.** 8 new offline cases (section 8), including the live
$8,848,545,792 "small cap"; mutation-checked (7 more breaks, all caught).
The live band and price checks are now exact. Offline: 481 passed.
Re-run by the maintainer after the fix: **all passing**, offline and live.

```
LIVE_YF=1 pytest tests/test_live_yfinance.py -v -k "top_performers or last_year or 52_week"
```
