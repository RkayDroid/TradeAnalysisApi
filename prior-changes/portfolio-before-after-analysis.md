# Portfolio feature: before and after

| | |
|---|---|
| **Baseline** | commit `9600c57` ("baseline"), API 3.10.0 |
| **After** | portfolio change (not yet committed), API **3.11.0** |
| **Companion docs** | [`portfolio-changes.md`](portfolio-changes.md) (decisions and API) · [`../test-reports/portfolio-test-report.md`](../test-reports/portfolio-test-report.md) (test results) |

All figures below were measured on the code itself: `wc -l` for lines,
`git diff --numstat` against the baseline, pytest run counts, and the
app's OpenAPI schema for routes.

---

## 1. At a glance

| | Before | After | Change |
|---|---:|---:|---:|
| API operations (OpenAPI) | 14 | **19** | +5 (all `/portfolio`) |
| State database tables | 2 (`users`, `watchlists`) | **4** | + `portfolios`, `portfolio_lots` |
| State database schema version | 1 | **1** | no bump; tables only added |
| Offline tests passing | 438 | **535** | **+97** |
| Tests collected (incl. skipped) | 471 | 568 | +97 |
| Skipped | 33 | 33 | unchanged (32 live tests + 1 existing skip) |
| Failures / regressions | 0 | **0** | — |
| Offline suite run time (warm, same machine) | ~16 s | ~17.5 s | +1.5 s |
| Upstream (Yahoo) calls by the new routes | — | **0** | — |

## 2. Lines of code

### By category

| Category | Before | After | Change |
|---|---:|---:|---:|
| Production code (`*.py`, top level) | 3,247 | **3,934** | **+687** (+21%) |
| Tests (`tests/*.py`) | 4,947 | **5,761** | **+814** (+16%) |
| Documentation (`*.md`, incl. this file) | 1,559 | **2,060** | **+501** |
| **Total** | 9,753 | **11,755** | **+2,002** |

### By file

| File | Before | After | Change | What |
|---|---:|---:|---:|---|
| `portfolio_store.py` | — | 336 | **new** | `PortfolioStore` interface, `SqlitePortfolioStore`, records, validation rules |
| `portfolio_router.py` | — | 341 | **new** | 5 routes, request models, summary calculation |
| `stores.py` | 31 | 39 | +8 | `portfolios` singleton; `/status` counts |
| `main.py` | 117 | 119 | +2 (8 added, 6 removed) | router registered, version 3.11.0, description, `DELETE /cache` docstring |
| `state_db.py` | 61 | 61 | 0 (1 line edited) | docstring only |
| `tests/test_portfolio.py` | — | 811 | **new** | 97 tests |
| `tests/conftest.py` | 380 | 382 | +2 | reset portfolios between tests |
| `tests/test_cache.py` | 829 | 830 | +1 | `/status` assertion includes the two new counts |
| `README.md` | 803 | 911 | +108 | §7 Portfolio, status example, cost table, tests, layout |
| `prior-changes/portfolio-changes.md` | — | 83 | **new** | decision record |
| `test-reports/portfolio-test-report.md` | — | 111 | **new** | test summary report |
| `prior-changes/portfolio-before-after-analysis.md` | — | 199 | **new** | this document |

Existing files changed: 6, with 143 lines added and 22 removed (`git diff --stat`).
**Existing route code was not touched**: `stock_router.py`, `watchlist_*`, `user_*`, `cache.py`,
`sector_*` and `rate_limit.py` are unchanged. Every existing response is the same, except that
the `state` block of `/status` gains `portfolios` and `portfolio_lots`.

**Tests vs production:** the new feature has 811 lines of tests for
677 lines of production code (1.2 : 1), in line with the rest of the
project (4,947 : 3,247 ≈ 1.5 : 1 before).

## 3. Architecture

### Before

```
POST /user ─────────────► SqliteUserStore ──────┐
/watchlist (CRUD) ──────► SqliteWatchlistStore ─┼─► StateDatabase (state.sqlite: users, watchlists)
                                                │
/stock, /sector, GET|PUT /watchlist ─► stock_router ─► TieredCache ─► Yahoo (budgeted)
```

No way to record owned stock or cash.

### After

```
POST /user ─────────────► SqliteUserStore ───────┐
/watchlist (CRUD) ──────► SqliteWatchlistStore ──┼─► StateDatabase (state.sqlite: users, watchlists,
/portfolio (5 routes) ──► SqlitePortfolioStore ──┘                  portfolios, portfolio_lots)
        │
        └─ summary computed per read (Decimal); no link to stock_router, cache or Yahoo
```

| Route | Purpose |
|---|---|
| `POST /portfolio` | create (one per user) with cash per currency |
| `GET /portfolio/{id}` · `GET /portfolio?userId=` | cash + summary by currency + lots |
| `DELETE /portfolio/{id}` | portfolio, cash and lots removed (cascade) |
| `POST /portfolio/{id}/lots` | record a purchase (symbol, date, quantity, price, currency) |

## 4. Test cases

### By file

| File | Before | After |
|---|---:|---:|
| `test_portfolio.py` | — | **97** |
| `test_window_rule.py` | 102 (1 skipped) | 102 (1 skipped) |
| `test_watchlist.py` | 71 | 71 |
| `test_sector_top_performers.py` | 69 | 69 |
| `test_cache.py` | 63 | 63 (1 assertion updated) |
| `test_insights_endpoint.py` | 36 | 36 |
| `test_live_yfinance.py` | 32 (opt-in, skipped) | 32 (opt-in, skipped) |
| `test_historic_endpoint.py` | 31 | 31 |
| `test_users.py` | 21 | 21 |
| `test_symbol_status.py` | 19 | 19 |
| `test_sectors.py` | 10 | 10 |
| `test_snapshot_endpoint.py` | 9 | 9 |
| `test_dotted_tickers.py`, `test_rate_limit.py` | 4 + 4 | 4 + 4 |
| **Total collected** | **471** | **568** |

### The 97 new tests by area

| Area | Tests |
|---|---:|
| `POST /portfolio` (incl. 17 invalid-input cases) | 27 |
| `POST /portfolio/{id}/lots` (incl. 23 invalid-input cases) | 28 |
| `GET` by id and by user | 9 |
| Summary calculation (Decimal maths, rounding, grouping, order) | 8 |
| `DELETE` | 5 |
| End-to-end lifecycle (several currencies, numbers checked after every step, then delete) | 1 |
| Across the API (no Yahoo calls, `/status`, `DELETE /cache`, OpenAPI) | 4 |
| Store on its own (persistence, cascade, upgrade of an existing state file) | 15 |

**Fault injection:** 12 bugs were deliberately introduced into the code
one at a time. The portfolio tests caught **12 of 12**; the lifecycle
test alone caught 10 (the other two are covered by dedicated tests).
Details are in the test report.

## 5. Gaps and bugs fixed along the way

### 5.1 Design gaps closed during review

| # | Gap | How it was closed |
|---|---|---|
| D1 | First draft was over-engineered (live valuation, names, lot editing, several portfolios per user) | Scope reduced over three review rounds to 5 routes, with one portfolio per user and no Yahoo calls |
| D2 | A lot's currency was to be taken from the stock, but with no Yahoo lookup and no base currency there was nothing to take it from, so the summary couldn't group lots by currency | `currency` is **required** on each lot |
| D3 | "Ids in the body" conflicted with the route list, which had `{portfolioId}` in the path | Ids kept in the path, as the routes were defined |
| D4 | `GET /portfolio` had no way to say which portfolio | Both `GET /portfolio/{id}` and `GET /portfolio?userId=`; the user lookup is how a client finds its id |
| D5 | Existing risk in `PUT /watchlist`: it saves the change and *then* fetches prices, so it can return `502` even though the write succeeded | Avoided for portfolios: every write returns the stored record and never calls Yahoo. The watchlist itself was **not changed** (out of scope) |
| D6 | "Clears positions" was ambiguous (lots only, or the whole portfolio?) | Decided: `DELETE` removes the portfolio, its cash and its lots; the user can start over |

### 5.2 Code-level gaps closed during implementation

C1–C3 are problems that were reproduced. C4–C5 are safeguards built in from the start, listed for completeness. C6 is a test that had to follow a contract change.

| # | Problem or risk | Fix | Test |
|---|---|---|---|
| C1 | **Unbounded amounts cause a permanent `500`**: with no upper limit, a lot priced at about 1e55 or more is accepted (`201`), and then every `GET` of that portfolio fails with `500` (the rounding step overflows). Since a single lot can't be removed, the portfolio stays unreadable until it is deleted | Amounts must be below 10¹² with at most 8 decimal places (otherwise `422`); the summary is calculated at 60-digit precision, which is exact for every accepted value | `test_summary_handles_the_largest_accepted_values_exactly`, 422 cases for too-large values and too many decimal places |
| C2 | **Loose date parsing**: pydantic's `date` type accepts `0` as 1970-01-01 and the Unix timestamp `1736899200` as 2025-01-15 | `tradeDate` is a string that must match `YYYY-MM-DD` and be a real calendar date | 6 `tradeDate` cases in the 422 tests (incl. `0`, `2025-02-30`) |
| C3 | **Rounding errors with floats** (3 × 0.1 × 0.1 = 0.030000000000000006) | `Decimal` throughout, stored as text | `test_summary_is_exact_decimal_arithmetic`; a fault-injected float version was caught by 3 tests |
| C4 | *(safeguard)* **Records could be changed in place**: a frozen dataclass still lets a caller modify the `cash` dict inside it | `cash` is a read-only mapping (`MappingProxyType`) | `test_store_roundtrip_one_per_user_and_records_are_read_only` |
| C5 | *(safeguard)* **Validation in one layer only**: direct store calls could bypass the request models | Shared rules (`clean_currency`, `clean_amount`, `clean_cash`) used by both the request models and the store | `test_store_refuses_invalid_lots` (8 cases), `test_store_refuses_invalid_portfolios` |
| C6 | **`/status` contract**: an existing test pinned the exact `state` block | Test updated for the two new counts; the change is documented | `test_status_reports_where_the_stored_state_lives` |

### 5.3 Mistakes in my own work, caught before delivery

| # | Mistake | How it was caught | Fix |
|---|---|---|---|
| S1 | Wrong expected value in a test (1,750 + 1,000 + 300 written as 3,000; it is 3,050) | The test failed on its first run | Third lot's price changed to 250, so the intended 3,000 / 16 = 187.5 holds |
| S2 | The lifecycle test missed unsorted symbols: its second USD stock (MSFT) already sorted after AAPL, so unsorted output looked correct | Fault injection: the "symbols not sorted" bug passed the test | Replaced by AAL, which sorts *before* AAPL but is recorded after it |
| S3 | The lifecycle test missed unsorted currencies: comparing dicts with `==` ignores key order | Fault injection: the "currencies not sorted" bug passed the test | The helper now also checks the key order of `cash` and `summary` |
| S4 | The change note said pydantic's `date` accepts `"20250115"`; it actually rejects it (the real cases are `0` and Unix timestamps), and it claimed a `500` without a measured threshold | Re-checking both claims while writing this analysis | `portfolio-changes.md` corrected; C1 and C2 above give the verified behaviour |

### 5.4 Existing issues seen but left alone (outside this change)

| Item | Note |
|---|---|
| `PUT /watchlist` can return `502` after a successful write | See D5. Worth its own change if the behaviour matters to clients |
| 1 skipped test in `test_window_rule.py` | Existing: the fixture's hourly bars don't reach 300 days back. Same result on the baseline |

## 6. Remaining gaps (deliberate v1 limits)

| Gap | Effect | Possible follow-up |
|---|---|---|
| Cash set at creation only | A balance can't change after a trade or deposit | `PUT /portfolio/{id}` for cash, or a cash ledger |
| No editing or removing single lots | A mistyped lot can only be fixed by deleting the whole portfolio | `PUT` / `DELETE /portfolio/{id}/lots/{lotId}` |
| No cap on lots per portfolio | Very large portfolios aren't bounded; performance with thousands of lots is untested | A limit similar to the watchlist's `MAX_SYMBOLS` |
| Symbols grouped as typed | `BRK.B` and `BRK-B` become two positions | Normalise dotted share classes when a lot is written |
| No sells, dividends, fees, splits, currency conversion or market value | Records only what was bought | Future rounds, if needed |
| Several server processes writing at once not tested | One-per-user is a database constraint, so it holds; the rest is covered only in a single process | A test with several processes |

## 7. Verification

```
.venv/bin/pytest                                           → 535 passed, 33 skipped, 0 failed
.venv/bin/pytest tests/test_portfolio.py                   → 97 passed
.venv/bin/pytest tests/test_portfolio.py -k lifecycle      → 1 passed
```

A manual check against a real `uvicorn` server with a file-backed state
database covered create, add a lot, a lot missing `currency` → `422`, a
**server restart**, `GET` by user, `/status` counts, `DELETE` → `404`.
Data survived the restart and the server log had no errors.
