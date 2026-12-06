# Sectors, sector top performers and `/stock` seeding: change summary

| | |
|---|---|
| **Scope** | New `GET /sector` (the sector list) and `GET /sector/{sector}/top-performers` (a sector's best stocks today, refreshed hourly); the screener fetch behind it also seeds `/stock/{symbol}` so both agree; `/status/{symbol}` shows where a snapshot came from; the sandbox can now run the app |
| **API version** | 3.7.0 → 3.8.0 (sector list) → 3.9.0 (top performers) → **3.10.0** (seeding) |
| **Tests** | 359 → **438** offline tests passing (+79); 29 → **32** opt-in live tests (+3), **all passing against real Yahoo** (run by the maintainer) |
| **Lines (wc -l)** | production `.py` 2,837 → 3,247 (**+410**); tests 4,135 → 4,946 (**+811**); README 632 → 810 (**+178**) |
| **Unchanged** | the shape of every existing response; `/historic`, `/insights`, users, watchlists, the rate limiter, both SQLite files' schemas; `cache.py` |

---

## 1. The use case

> Find a way to get or cache the **sector** of stocks, and add an API that
> returns the **top performers/movers of a sector**.

It was delivered in three steps, each agreed before it was built:

1. **Explore** yfinance for sector data (no changes).
2. **`GET /sector`**: the list of sectors.
3. **Top performers of a sector "for the last 24 hours", refreshed
   hourly**, and then, after the question *"does a top performer
   coincide with `/stock/{symbol}` for the same symbol?"*, **seeding the
   snapshot from the same fetch** so it does.

**What the review found** (from the yfinance 1.7.0 source; Yahoo was not
reachable from the sandbox):

* The snapshot already had `sector`, from `.info`, but cached for 5
  minutes with the price, although a sector practically never changes.
  `.info` also carries `sectorKey`, `industry` and `industryKey`, which
  the service threw away.
* yfinance offers `Sector` / `Industry` (overview, largest companies,
  year-to-date performers, industries) and **`yf.screen`**, Yahoo's equity
  screener: sector + region + size filters, **sorted by today's %
  change, up to 250 stocks in one request**. Nothing else in yfinance
  returns many quotes in one request (`download` and `Tickers` are one
  request per symbol).
* Pitfalls found and designed around: the screener only accepts the
  display name (`"Technology"`), `Sector()` only the key (`technology`);
  32 of yfinance's 145 derived *industry* keys are wrong; `Sector` /
  `Industry` swallow errors (including rate limits) by default and
  re-fetch on every property read; `/stock/sectors` would be captured by
  `/stock/{ticker}`; `requirements.txt`'s `yfinance>=0.2.40` was already
  too old for the code.

---

## 2. Decisions (in the order they were made)

| # | Question | Options weighed | Decision |
|---|---|---|---|
| 1 | Where the sector list lives | state DB table, cache entry, live `Sector()` calls, code | **In code** (`sectors.py`): reference data. The cache can evict and `DELETE /cache` wipes it; the state DB is for user data and would still need seeding from code. Zero upstream cost |
| 2 | Route | under `/stock`, top-level | **`/sector`**: `/stock/{ticker}` would read `/stock/sectors` as a symbol |
| 3 | Sector identity | key or name | **Both** served; `{sector}` accepts either, case-insensitive (`technology`, `Financial Services`) |
| 4 | Own list vs yfinance's constant | import `SECTOR_INDUSTY_MAPPING`, own copy | **Own copy**, with tests that it still agrees with yfinance and with the screener's accepted values |
| 5 | "Last 24 hours" | today's session change, literal rolling 24 h, incl. extended hours | **Today's session change** (maintainer). A literal 24 h is 0 % for every stock before Monday's open, and costs one request per stock |
| 6 | Data source | screener, `Industry` YTD performers, rolling 24 h from per-stock history, `day_gainers` split by sector | **Screener**: 1 request per sector |
| 7 | Hourly refresh | 1 h after fetch, on the clock hour, background job, market-aware | **On demand, on the clock hour** (maintainer: on demand). One hourly snapshot for all sectors; a stable key keeps stale-if-error working; no scheduler |
| 8 | One sector or all | per sector, all sectors, both | **Per sector** (maintainer) |
| 9 | `limit` | — | **Default 10, maximum 20** (maintainer); the entry holds the top 20, so one request serves every `limit` |
| 10 | Which stocks compete | client-set filters, fixed | **Fixed: US, market cap ≥ $2B, price ≥ $5** (Yahoo's own "day gainers" thresholds); part of the cache key; client-set filters would multiply requests |
| 11 | A falling sector | only gainers, ranked best | **Ranked best, even if negative** |
| 12 | Agreement with `/stock/{symbol}` | C1 document + snapshot `asOf`; C2 symbols only, client calls `/stock`; **C3 seed the snapshot from the screener**; C4 refresh the list every 5 min | **C3** (maintainer): same price at fetch time, and the `/stock` calls that follow are free. C2 would cost ~240 requests/hour per watched sector |
| 13 | Analyst figures when seeding | seed them too, leave them | **Leave them** (maintainer: they don't change within a session); `/insights` keeps its 24 h entry and fetches `.info` itself |
| 14 | Incomplete screener quotes | seed with nulls, skip | **Skip**: a seeded snapshot never has a null a fetched one would not |
| 15 | Seeing the seeding | nothing, a field in `/status/{symbol}` | **`info.source`**: `info` or `sector-screener` |
| 16 | yfinance floor | — | **`>=0.2.54`**: `screen` and `YFRateLimitError` arrived in 0.2.52; 0.2.54 is the oldest release the suite was run on |

---

## 3. Before and after, at a high level

### Before (v3.7.0)

```
GET /stock/{symbol} ──► {SYMBOL}:info (.info, 5 min) ─── "sector": "Technology" (display name only, 5-min TTL)
GET /stock/{symbol}/insights, /historic, /watchlist, /user, /status, /status/{symbol}
```

* No sector list, no way to rank stocks, and no call that returns more
  than one symbol's quote.
* In the sandbox the app could not start (`No module named 'yfinance'`).

### After (v3.10.0)

```
GET /sector ─────────────────────────► sectors.py (11 sectors, key + name; no call, no cache)

GET /sector/{sector}/top-performers ─► fetch_top_performers ─► sector:{key}:top-performers:us:2000000000:5
        ?limit=1..20 (default 10)        1 yf.screen request        (top 20, fresh until the next clock hour)
                                                │
                                                └─ seeds ─► {SYMBOL}:info for each ranked stock (5 min, source=sector-screener)
                                                            ({SYMBOL}:insights left alone)

GET /stock/{symbol}, /watchlist ─────► {SYMBOL}:info  ── a HIT at the list's price right after it
GET /status/{symbol} ────────────────► info.source: "info" | "sector-screener"
```

### New response: `GET /sector/technology/top-performers?limit=2`

```json
{
  "sector": {"key": "technology", "name": "Technology"},
  "region": "us",
  "filters": {"minMarketCap": 2000000000, "minPrice": 5},
  "asOf": "2026-11-16T15:00:04Z",
  "nextRefreshAt": "2026-11-16T16:00:00Z",
  "count": 2,
  "performers": [
    {"rank": 1, "symbol": "XYZ", "name": "Xyz Corp", "price": 51.2, "change": 4.1, "changePercent": 8.7,
     "previousClose": 47.1, "marketCap": 12000000000, "volume": 8100000, "currency": "USD",
     "exchange": "NMS", "marketState": "REGULAR", "marketTime": "2026-11-16T14:59:58Z"},
    {"rank": 2, "symbol": "ABC", "...": "..."}
  ]
}
```

Headers `X-Cache: HIT|MISS|STALE|BYPASS` and `Age`; both readable by the
browser (CORS). `404` unknown sector and `422` bad `limit`, both before
any call; `429` / `502` otherwise, unless the previous hour can be served
stale.

### Does a top performer match `/stock/{symbol}`?

| Field | Before | After |
|---|---|---|
| symbol, name, exchange, currency, sector | same Yahoo data, same rules | same |
| price | whatever each fetched, up to an hour apart | **identical for the 5 minutes after the list is fetched** (one fetch wrote both); then the snapshot refreshes every 5 min and the list at the hour, so they drift apart again during the session |
| cost of `/stock/{symbol}` right after the list | 2 requests | **0** |

### Upstream budget

| Traffic | Before | After |
|---|---|---|
| `GET /sector` | n/a | **0** |
| one sector's top performers, polled continuously | n/a | **≤ 1 request/hour** (any `limit`) |
| all 11 sectors polled continuously | n/a | **≤ 11 requests/hour** (0.6 % of the 1,800/hour budget) |
| `/stock/{symbol}` for the 10 stocks of a list just fetched | 20 requests | **0** (seeded) |
| a literal rolling 24 h (rejected option) | n/a | would have been ~275–550 requests/hour |

### Developer environment (sandbox)

| | Before | After |
|---|---|---|
| `uvicorn main:app` | fails: the system Python has no yfinance / curl_cffi / pytest, and refuses `pip install` (PEP 668) | `.venv` (git-ignored) from `requirements-dev.txt`; README section *Running in the sandbox* |
| Yahoo from the sandbox | unreachable (DNS resolves PyPI only) | unchanged: the offline suite covers development, live tests run on a machine with internet |

---

## 4. What changed, file by file

| File | Change |
|---|---|
| `sectors.py` (new) | The 11 sectors (`Sector(key, name)`, ordered by name) and `find_sector` (key or name, trimmed, case-insensitive). Stdlib only |
| `sector_router.py` (new) | `GET /sector`; `GET /sector/{sector}/top-performers` (404 unknown sector, `limit` 1–20 validated by FastAPI, `X-Cache`, `Age`, slices the cached top 20) |
| `stock_router.py` | **`TOP_PERFORMERS_REFRESH_SECONDS`** (`MWL_TOP_PERFORMERS_REFRESH_SECONDS`, 3600). **Top-performers section:** universe constants, `TopPerformers`, cache key (`sector:` namespace, universe in the key), `_next_refresh` (next multiple of the interval = top of the hour), `_performer` (field mapping, NaN → null, epoch → ISO), `_best_first` (local re-sort, nulls last), `fetch_top_performers` (one `yf.screen` through the limiter and `_cached`, TTL to the hour, stale-if-error, malformed answer → 502 and not cached). **Seeding:** `_SEED_REQUIRED`, `_seedable`, `_seed_snapshots` (writes `{SYMBOL}:info` exactly as a `.info` fetch would, plus `sector` and `source`; never `insights`; only on a real fetch; only the ranked 20). **`/status/{symbol}`:** `info.source`. Module and `_fetch_info` docstrings updated (the `info` entry has a second writer) |
| `main.py` | Registers the sector router; version 3.10.0; description; CORS comment; `/status/{symbol}` docstring (`source`) |
| `requirements.txt` | `yfinance>=0.2.40` → `>=0.2.54`, with the reason |
| `README.md` | *Running in the sandbox*; section 4 *Sectors* (list, top performers: fields, refresh, cost, consistency with `/stock`); snapshot cost note; cost table; cache-key table; caching rule *the snapshot has a second source*; `/status/{symbol}` `source`; `X-Cache` / `Age` lists; test counts and descriptions; layout |
| `tests/conftest.py` | `FakeScreener` installed for **every** offline test (no test can reach Yahoo's screener), `screener` fixture |
| `cache.py`, `watchlist_router.py`, `user_router.py`, stores, `state_db.py`, `rate_limit.py` | **No change** |

---

## 5. Lines of code affected

Exact counts against the git baseline (`wc -l`; added / removed from
`git diff --numstat`). Counts include docstrings, comments and blanks.

| File | Before | After | Added | Removed | Net |
|---|---:|---:|---:|---:|---:|
| `stock_router.py` | 1,249 | 1,461 | 222 | 10 | +212 |
| `sector_router.py` (new) | 0 | 133 | 133 | 0 | +133 |
| `sectors.py` (new) | 0 | 60 | 60 | 0 | +60 |
| `main.py` | 112 | 117 | 14 | 9 | +5 |
| other production files (`cache.py`, routers, stores, `state_db.py`, `rate_limit.py`) | 1,476 | 1,476 | 0 | 0 | 0 |
| **Production total** | **2,837** | **3,247** | **429** | **19** | **+410** |
| `tests/test_sector_top_performers.py` (new) | 0 | 608 | 608 | 0 | +608 |
| `tests/test_sectors.py` (new) | 0 | 112 | 112 | 0 | +112 |
| `tests/test_live_yfinance.py` | 334 | 398 | 64 | 0 | +64 |
| `tests/conftest.py` | 354 | 380 | 26 | 0 | +26 |
| `tests/test_symbol_status.py` | 184 | 185 | 1 | 0 | +1 |
| other test files | 3,263 | 3,263 | 0 | 0 | 0 |
| **Test total** | **4,135** | **4,946** | **811** | **0** | **+811** |
| `README.md` | 632 | 810 | 195 | 17 | +178 |
| `requirements.txt` | 10 | 13 | 4 | 1 | +3 |

**New production components** ("code" = executable lines, measured with
Python's tokenizer; the rest is docstrings, comments and blanks):

| Component | File | Lines | Code | Docs / comments / blank |
|---|---|---:|---:|---:|
| Sector taxonomy + `find_sector` | `sectors.py` | 60 | 22 | 38 |
| Routes `GET /sector`, `GET /sector/{sector}/top-performers` | `sector_router.py` | 133 | 46 | 87 |
| `TOP_PERFORMERS_REFRESH_SECONDS` setting | `stock_router.py` | 6 | 1 | 5 |
| `INFO_SOURCE` / `SOURCE_*` constants | `stock_router.py` | 6 | 3 | 3 |
| Top performers: universe, row shape, ranking, refresh clock | `stock_router.py` | 74 | 42 | 32 |
| Seeding (`_seedable`, `_seed_snapshots`) | `stock_router.py` | 44 | 19 | 25 |
| `fetch_top_performers` | `stock_router.py` | 58 | 34 | 24 |
| `/status/{symbol}` `source` | `stock_router.py` | 6 | 5 | 1 |

About **170 executable lines** are new. The rest of the +410 is
documentation, following the project's convention (the endpoint
docstrings are also the OpenAPI `/docs`).

---

## 6. Test cases built

### Totals

| Suite | Before | After | New |
|---|---:|---:|---:|
| Offline, collected | 360 (359 passed, 1 skipped) | 439 (**438 passed**, 1 skipped) | **+79** |
| Live (`LIVE_YF=1`) | 29 | 32 | **+3** |

| File | Collected before | After | Notes |
|---|---:|---:|---|
| `tests/test_sector_top_performers.py` | 0 | 69 | new (45 functions, parametrised) |
| `tests/test_sectors.py` | 0 | 10 | new |
| `tests/test_live_yfinance.py` | 29 | 32 | + sector list, top performers, seeded-vs-fetched snapshot |
| `tests/test_symbol_status.py` | 19 | 19 | 1 expected dict gains `"source": "info"` |
| all other files | 341 | 341 | unchanged and passing |

### New tests, by area

**`GET /sector`** (`test_sectors.py`)
- exact list and order; no upstream call, no budget, no cache entry, no `X-Cache`
- served with the budget at zero and with the cache off; bodies independent between requests
- `/stock/sector` still a symbol; OpenAPI tag
- keys unique and URL-safe, names unique and sorted
- names = the values the screener accepts; keys = yfinance's sector table slugged (works with both table layouts: by name from 0.2.66, by key before)

**Top performers: response** (`test_sector_top_performers.py`)
- ranked by % change, best first, default 10; exact body and record shape
- `limit` 1 / 5 / 20; at most 20 kept even if Yahoo sends 25; `0`, `21`, `-1`, `ten`, `2.5` → 422 with no call
- fewer stocks than `limit`; none → 200 with an empty list; a falling sector ranked best-first with negative values
- missing or NaN change → null and ranked last; name falls back to `shortName`; NaN → null; quotes without a symbol skipped

**Top performers: sector and request**
- key or name, any case (6 spellings); unknown (`crypto`, GICS `Information Technology`, …) → 404, no call, no budget
- the exact screener query (sector display name, `region us`, market cap ≥ 2B, price ≥ 5, `percentchange` descending, `size 20`); one request charged per fetch

**Top performers: hourly refresh**
- one call per sector per hour whatever the `limit` (MISS, HIT, HIT)
- 13:20 MISS → 13:59:59 HIT (`Age` 2399, old data) → 14:00:00 MISS with new data, `nextRefreshAt` 15:00
- fetched at 13:59:30, still refreshed at 14:00; sectors cached separately; interval configurable (900 s → 13:30); cached rows never altered by a request

**Top performers: failures**
- Yahoo failure → 502 (no `X-Cache`); Yahoo rate limit → 429; budget at zero → 429 with no call
- malformed answers (`{}`, `quotes: null`, `quotes: "x"`, `None`) → 502 and nothing cached
- previous hour served `STALE` when Yahoo is down or the budget is gone (old `asOf`, `nextRefreshAt` in the past, real `Age`); not beyond the stale allowance
- cache off → `BYPASS`, a call every time; sector entries never appear in `/status/{symbol}`; `DELETE /cache` drops them; `/stock/sector` unaffected

**Seeding `/stock/{symbol}`**
- `/stock/{symbol}` right after the list: HIT, **no request**, same price / name / exchange / currency as the performer
- a seeded snapshot **equals** the one a `.info` fetch with the same values gives
- exactly the ranked 20 are seeded (5-minute TTL), not the rest; `sector` = the sector screened
- `/status/{symbol}` shows `source` `info` vs `sector-screener`
- analyst figures untouched (entry not rewritten, still a HIT); without an insights entry, `/insights` still fetches `.info` (which then rewrites the snapshot)
- incomplete quotes not seeded (missing `language`, `market`, `exchange`, `currency`, price, NaN price, both names) → `/stock` fetches `.info` as before
- seeded snapshot lives 5 minutes; a cached list does not re-seed; a remembered "unknown symbol" is replaced
- seeding costs no request and leaves the list's `X-Cache` alone (21 entries: list + 20 snapshots); a watchlist of seeded stocks is a HIT; cache off → no seeding

**Live (opt-in, all passing against real Yahoo)**
- every `/sector` key is a Yahoo sector with the same name (`yf.Sector`)
- Technology top performers: field names, **`changePercent` in percent** (= `change / previousClose × 100`), sorted, within the filters, `marketTime` in UTC, second request a HIT
- a seeded snapshot equals a `.info`-fetched one for the same stock (identity fields equal, price within 2 %)

### Existing tests changed

| Test | Why |
|---|---|
| `test_symbol_status.py::test_view_after_a_snapshot_and_a_window` | the `info` section gains `"source": "info"` |

### How the tests were checked (mutation testing)

The code was broken on purpose; each break must fail at least one test,
and all did:

| Deliberate break | Tests failing |
|---|---:|
| fixed 1-hour TTL instead of the clock hour | 5 |
| no local re-sort of the screener's rows | 7 |
| cache key ignores the sector | 1 |
| screener call not charged to the budget | 3 |
| screener asked in ascending order | 1 |
| no seeding | 10 |
| completeness check removed (seeds incomplete quotes) | 7 |
| seeded with the list's TTL (to the hour) instead of 5 min | 3 |
| seeded `sector` not the sector screened | 4 |
| seeding also overwrites the analyst figures | 3 |
| seeds every quote, not only the ranked 20 | 1 |

Running the suite on yfinance 0.2.54 exposed one real bug in a test
written in this work: it imported `SECTOR_INDUSTY_MAPPING_LC`, which
0.2.54 lacks, and yfinance's sector table is keyed by slug before 0.2.66.
The test now slugs the table itself and works with both.

---

## 7. Verification performed

* Offline suite: **438 passed, 33 skipped** (32 live + 1 pre-existing) on
  **yfinance 1.7.0** (FastAPI 0.162, pandas 3.1) **and on yfinance 0.2.54**.
* **Live tests, run by the maintainer on a machine with internet: all 32
  pass**, including the three new ones. The maintainer also exercised the
  new endpoints by hand and reports they work as designed.
* Sandbox, real `uvicorn` server (no Yahoo): `/sector` 200; unknown
  sector 404; `limit=21` / `limit=0` 422; top performers 502 (DNS, not
  500); README's sandbox instructions followed step by step.
* Sandbox, real server with `yf.screen` stubbed: MISS → HIT on a
  different `limit`, one request charged, `X-Cache` / `Age` exposed to
  the browser; `/stock/{top symbol}` a HIT with the list's price, name,
  exchange and currency; `/status` `source: sector-screener`;
  `/insights` went to Yahoo on its own.

---

## 8. Contract changes and deployment notes

* **New routes:** `GET /sector`, `GET /sector/{sector}/top-performers`.
* **`/status/{symbol}`:** the `info` section gains `source` (additive).
* **`/stock/{symbol}` and watchlists: same shape.** For 5 minutes after a
  top-performers fetch their values come from the screener instead of
  `.info` — the same Yahoo quote fields, verified equal by the live test.
* **New setting:** `MWL_TOP_PERFORMERS_REFRESH_SECONDS` (default 3600).
  Region and filters are constants (`TOP_PERFORMERS_*` in
  `stock_router.py`) and part of the cache key.
* **New cache entries** under `sector:` (cleared by `DELETE /cache`); up to
  20 seeded snapshots per sector fetch in the memory tier (entries pushed
  out are read back from the disk tier, not from Yahoo).
* **Dependency floor:** `yfinance>=0.2.54`. Run `pip install -r
  requirements.txt` when upgrading from an environment older than that.
* No migration; no change to either SQLite file's schema.

## 9. Deferred / follow-ups

* **Per-stock profile** (analysis option A1): keep `sectorKey`,
  `industry`, `industryKey` from `.info` in a long-lived `{SYMBOL}:profile`
  entry (e.g. 7 days), optionally `/stock/{symbol}/profile`.
* **Industries of a sector** from `yf.Sector(key).industries` (cached; not
  yfinance's derived keys, 32 of which are wrong), behind a wrapper that
  stops `Sector` / `Industry` from swallowing errors and re-fetching.
* Losers, most active, 52-week performers (other screener sort fields);
  other regions; GICS name aliases (`Information Technology`).
* A snapshot `asOf` (option C1), so clients can see its age as they can the list's.
* Batch quotes (Yahoo's v7 quote takes many symbols per request) for
  cheaper snapshots and names; needs yfinance internals.
* Pin exact dependency versions (a lock file); `requirements.txt` floors
  let a fresh install pick new majors (pandas 3 passed here).
* The housekeeping items noticed during this work are fixed: see section 11.

## 10. How to run

```
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt   # once (README: Running in the sandbox)
source .venv/bin/activate
pytest                                            # 438 offline tests
LIVE_YF=1 pytest tests/test_live_yfinance.py -v   # 32 live tests (network, a few dozen real requests)
uvicorn main:app --reload                         # then /docs, /sector, /sector/technology/top-performers, /status/NVDA
```

---

## 11. Housekeeping (follow-up)

The four items noticed during this work, fixed after the summary above
(its figures are the feature's and are left as they were):

| Item | Before | After |
|---|---|---|
| `.gitignore` | no `__pycache__/`: every run of the app or the tests left `__pycache__/` and `tests/__pycache__/` as untracked files | `__pycache__/` ignored at every level (checked with `git check-ignore`) |
| README references to files not in the repository | the layout listed `EVALUATION.md`, `SUMMARY-baseline-to-now.md`, `watchlist-users-changes.md`, `cache-changes.md`, `cache-runtime-report.md`, `state-persistence-changes.md`; *Caching* cited `EVALUATION.md` and `cache-runtime-report.md` | the layout lists the two notes that exist, oldest first; the two citations removed (the `WEEK`-from-`MONTH` idea is now "a possible follow-up") |
| Stale "in-memory store" docs | `watchlist_router.py`: "The store is in-memory … empty after a restart"; `tests/test_watchlist.py`: "the in-memory store behind it" | both say SQLite state database (the tests: an in-memory SQLite per session plus file-backed ones for the persistence tests) |
| Test-client warning | every run: `StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated; install httpx2 instead` | `requirements-dev.txt` adds `httpx2>=2.0; python_version >= "3.11"` next to `httpx` (Starlette ≤ 1.1 uses `httpx`, ≥ 1.2 prefers `httpx2`); **no warnings** |

| File | Added | Removed |
|---|---:|---:|
| `.gitignore` | 1 | 1 (a trailing blank line) |
| `README.md` | 2 | 9 (810 → 803 lines) |
| `requirements-dev.txt` | 6 | 1 |
| `watchlist_router.py` | 2 | 2 |
| `tests/test_watchlist.py` | 2 | 1 |

Verified: offline suite **438 passed, 33 skipped, no warnings** with
`httpx2` 2.16.0 and with the floor, 2.0.0; `pip install -r
requirements-dev.txt` parses the `python_version` marker; `pip check`
clean; no other package changed version. No behaviour changed.
