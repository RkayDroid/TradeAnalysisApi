# Analyst insights endpoint and symbol-keyed cache: change summary

| | |
|---|---|
| **Scope** | New `GET /stock/{symbol}/insights`; cache re-keyed per symbol, with separate TTLs for the snapshot (5 min) and the insights (24 h); data age (`asOf` / `Age`); new `GET /status/{symbol}` |
| **API version** | 3.5.0 → **3.7.0** |
| **Tests** | 294 → **359** offline tests passing (+65); 24 → **29** opt-in live tests (+5) |
| **Lines (wc -l)** | production `.py` 2,433 → 2,837 (**+404**); tests 3,304 → 4,135 (**+831**); README 526 → 631 (**+105**) |
| **Unchanged** | `/stock/{symbol}` and watchlist responses; `/historic` behaviour; `watchlist_router.py`, stores, rate limiter; the L2 cache file format |

---

## 1. The use case

> Expose analyst recommendation data for a symbol, either as an option on
> `/stock/{symbol}` (`showRecommendations`) or as a sub-resource
> (`/stock/{symbol}/recommendations`). Pick whichever is better after
> weighing the pros and cons. The data comes from yfinance's `.info`:
>
> `recommendationKey`, `recommendationMean`, `numberOfAnalystOpinions`,
> `targetHighPrice`, `targetLowPrice`, `targetMeanPrice`, `targetMedianPrice`
> and, for financial health, `totalCash`, `totalDebt`, `revenueGrowth`,
> `profitMargins`.

**What the review found:** all 11 fields come from Yahoo's `financialData`
quoteSummary module. yfinance's `.info` *already* requests that module
for every snapshot; the snapshot simply threw those fields away. So the
feature needs **no new upstream source**. The real design questions were
the API shape and how to cache the data without spending more of the
~2,000 requests/hour Yahoo budget.

---

## 2. Decisions (in the order they were made)

| # | Question | Options weighed | Decision |
|---|---|---|---|
| 1 | API shape | A: `?showRecommendations=` flag on the snapshot. B: sub-resource. C: generic `?include=` | **B**: a separate resource, like `/historic`. The snapshot contract (exactly 10 fields, embedded verbatim in watchlists) stays untouched, and the new route has one stable shape. |
| 2 | Route name | `/recommendations`, `/analyst`, `/insights` | **`/stock/{symbol}/insights`**, because half the fields are financial health, not recommendations |
| 3 | Response shape | flat vs grouped | **Grouped**: `recommendation`, `priceTarget`, `financialHealth` (Yahoo field names kept) |
| 4 | ETFs / indices / funds | 404 vs 200 with nulls | **200, with every figure `null`** (like the snapshot's `sector`); nulls are per field, never per group |
| 5 | No analyst coverage | Yahoo sends `recommendationKey: "none"` | **`null`** |
| 6 | Currencies | one vs both | **Both**: `currency` (trading, for price targets) and `financialCurrency` (reporting, for cash/debt; e.g. TSM is USD/TWD) |
| 7 | Caching | C1: own `.info` call. C2: one shared entry. C3: one fetch feeding two entries with different TTLs | **C2 first** (shipped in the first round as `info:{SYMBOL}`), then replaced by the design in rows 8–12 |
| 8 | Cache layout | `{symbol} → [GUIDs]` index vs symbol-prefixed keys | **Symbol-prefixed keys**: the same per-symbol grouping with no index that could drift from its values, one lookup per read, and no extra locking |
| 9 | Insights refresh | only after expiry vs on every `.info` fetch | **On every `.info` fetch**. It is free, and it keeps insights as fresh as the latest snapshot. |
| 10 | Expired insights | wait for a snapshot call vs fetch | **`/insights` makes the `.info` call itself** |
| 11 | Insights TTL | fixed vs configurable | **24 h by default, via `MWL_INSIGHTS_TTL_SECONDS`** |
| 12 | Data age | body field vs header | **Both**: `asOf` in the body and an `Age` header, with CORS `expose_headers` so the browser frontend can read `Age` and `X-Cache` |
| 13 | Per-symbol operations | `DELETE` and/or view | **`GET /status/{symbol}` only** (read-only, open like `/status`); no per-symbol delete |
| 14 | Old cache keys | migrate, wipe, or let them expire | **Let them expire**: L2 already sweeps entries past their stale allowance (≤ ~25 h) |
| 15 | Snapshot `asOf` | add vs keep the contract | **Not added**; the snapshot is unchanged |

---

## 3. Before and after, at a high level

### Before (as uploaded, v3.5.0)

```
GET /stock/{symbol}  ──► fetch_snapshot ──► cache  snapshot:{SYMBOL}  (built 10-field dict, 5 min)
                                │                    └─ the rest of .info, incl. financialData: discarded
GET /stock/{symbol}/historic ─► _load_window ─► cache chart:{SYMBOL}:{interval}:{first}:{day_after}
dash retry memo ──────────────────────────────► cache alias:{SYMBOL}
GET /status ─► global counters only            CORS: no exposed headers (X-Cache unreadable by the browser)
```

* Cache keys were **type-first** (`snapshot:` / `chart:` / `alias:`), so a
  symbol's entries could not be listed together.
* There was no analyst or financial-health data, and no way to inspect
  the cache for one symbol.

### After (v3.7.0)

```
GET /stock/{symbol}          ─┐                         ┌─► {SYMBOL}:info      snapshot fields   5 min  (MWL_SNAPSHOT_TTL_SECONDS)
GET /watchlist/{id}          ─┤─► _fetch_info(kind) ──► │   one .info fetch writes BOTH, each with its own TTL
GET /stock/{symbol}/insights ─┘   (one lock per symbol) └─► {SYMBOL}:insights  insights fields  24 h   (MWL_INSIGHTS_TTL_SECONDS)
GET /stock/{symbol}/historic ───► _load_window ─────────────► {SYMBOL}:chart:{interval}:{first}:{day_after}  (rules unchanged)
dash retry memo ──────────────────────────────────────────────► {SYMBOL}:alias
GET /status/{symbol} ─► read-only listing of everything under "{SYMBOL}:"   (no upstream call, no cache side effects)
```

| Request | Cache state | Upstream cost | `X-Cache` |
|---|---|---|---|
| `/stock/X` or watchlist view | `X:info` fresh | 0 | HIT |
| `/stock/X` or watchlist view | `X:info` expired | `.info` = 2 calls; rewrites `X:info` **and** `X:insights` | MISS |
| `/stock/X/insights` | `X:insights` fresh (even if `X:info` expired) | 0 | HIT |
| `/stock/X/insights` | `X:insights` expired/missing | `.info` = 2 calls; rewrites **both** | MISS |
| any of the above, Yahoo failing / budget gone | expired entry within 1 h stale allowance | 0 | STALE |
| unknown symbol | `null` in both entries for 10 min | 2 calls once, then 0 | n/a (404) |

**Upstream budget (50 symbols, polled continuously):**

| Traffic | Before | After |
|---|---|---|
| Snapshot / watchlist polling | 1,200 calls/h | 1,200 calls/h (the price still needs `.info` every 5 min) |
| Insights-only polling | not available (1,200/h with the first-round C2) | **~4 calls/h** |
| Snapshot + insights together | n/a | 1,200 calls/h; insights ride along for free |
| `/insights` after a restart | n/a | served from L2 for up to 24 h |

### New response: `GET /stock/AAPL/insights`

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

Headers: `X-Cache: HIT|MISS|STALE|BYPASS` and `Age: <seconds since asOf>`.
404 for an unknown symbol; 429 when the budget is exhausted or Yahoo
rate-limits; 502 for any other upstream failure; never 500.

### New response: `GET /status/AAPL`

```json
{
  "symbol": "AAPL", "cacheEnabled": true,
  "info":     {"unknownSymbol": false, "state": "fresh", "storedAt": "…", "expiresAt": "…", "ageSeconds": 41, "ttlSeconds": 300,   "tiers": ["l1", "l2"]},
  "insights": {"unknownSymbol": false, "state": "fresh", "storedAt": "…", "expiresAt": "…", "ageSeconds": 41, "ttlSeconds": 86400, "tiers": ["l1", "l2"]},
  "alias": null,
  "charts": [{"interval": "1d", "firstDay": "2026-10-02", "dayAfter": "2026-10-17", "bars": 11, "state": "stale", "…": "…"}]
}
```

---

## 4. What changed, file by file

| File | Change |
|---|---|
| `stock_router.py` | **Key scheme:** `KIND_*` constants and `_key()`; every key is `{SYMBOL}:{kind}[:…]` (symbols upper-case, kinds lower-case, so no cross-symbol collision, even for inputs containing `:`). **`INSIGHTS_TTL_SECONDS`** (`MWL_INSIGHTS_TTL_SECONDS`, default 86400). **`_cached` generalised:** an optional `store` (one fetch → several entries, each with its own TTL) and `lock` (shared single-flight lock name); existing callers unchanged. **`_INFO_KINDS`:** a data-kind registry (`info`, `insights`), each with its fields and TTL; a new `.info`-derived kind is one line. **`_fetch_info(ticker, kind)`:** the single `.info` choke point (alias and dash-retry logic moved here unchanged); writes every kind on every fetch, plus `fetchedAt`. **`fetch_snapshot`:** same signature and output. **`/stock/{ticker}/insights`:** route, `_build_insights` (per-field nulls, `"none"`→null, NaN→null, integers kept), `asOf`, `Age`, and `fetch_insights`. **`symbol_cache_view`:** the `/status/{symbol}` body (exact-kind matching, states, tiers, TTLs). Module docstring and comments updated. |
| `cache.py` | **Read-only `peek_prefix`** on `MemoryCache`, `DiskCache` (indexed primary-key range scan) and `TieredCache` (merges tiers, reports `tiers`). No LRU touch, no promotion, no counters, no deletion; a failing L2 is handled like any other L2 operation. `Peeked` and `_prefix_upper_bound` helpers. Schema unchanged. |
| `main.py` | `GET /status/{symbol}`; CORS `expose_headers=["X-Cache", "Age"]`; description updated; version 3.7.0 |
| `README.md` | Insights section (fields, nulls, currencies, caching, `asOf`/`Age`), upstream-cost table, cache-key table and rules (two entries from one fetch, old keys), `/status/{symbol}`, CORS note, test counts, layout |
| `watchlist_router.py`, stores, `rate_limit.py`, `state_db.py` | **No change** |

---

## 5. Lines of code affected

Exact `wc -l` per file. The baseline was measured on the original upload
at the start of the review. The project has no version control, so
added/removed lines cannot be split; the **net** change is reported.
Counts include docstrings, comments and blank lines.

| File | Before | After | Net |
|---|---:|---:|---:|
| `stock_router.py` | 947 | 1,249 | +302 |
| `cache.py` | 451 | 516 | +65 |
| `main.py` | 75 | 112 | +37 |
| `watchlist_router.py`, `user_router.py`, `user_store.py`, `watchlist_store.py`, `state_db.py`, `stores.py`, `rate_limit.py` | 960 | 960 | 0 |
| **Production total** | **2,433** | **2,837** | **+404** |
| `tests/test_insights_endpoint.py` (new) | 0 | 482 | +482 |
| `tests/test_symbol_status.py` (new) | 0 | 184 | +184 |
| `tests/test_cache.py` | 727 | 829 | +102 |
| `tests/test_live_yfinance.py` | 271 | 334 | +63 |
| `tests/test_snapshot_endpoint.py` | 136 | 136 | 0 (1 test updated, 2 lines) |
| other test files and `conftest.py` | 2,170 | 2,170 | 0 |
| **Test total** | **3,304** | **4,135** | **+831** |
| `README.md` | 526 | 631 | +105 |
| **Grand total** | **6,263** | **7,603** | **+1,340** |

**New or reworked production components** (current line spans; "code"
means executable lines, the rest is docstrings, comments and blanks):

| Component | File | Lines | Code | Docs / comments / blank |
|---|---|---:|---:|---:|
| Key scheme (`KIND_*`, `_key`) | `stock_router.py` | 16 | 6 | 10 |
| `INSIGHTS_TTL_SECONDS` setting | `stock_router.py` | 6 | 1 | 5 |
| `_cached` (generalised: `store`, `lock`) | `stock_router.py` | 63 | 35 | 28 |
| `symbol_cache_view` | `stock_router.py` | 49 | 36 | 13 |
| `.info` kinds registry + `_fetch_info` (incl. ~20 moved lines of fetch/alias logic) | `stock_router.py` | 134 | 72 | 62 |
| Insights section (builder, route, `fetch_insights`) | `stock_router.py` | 100 | 34 | 66 |
| `Peeked`, `_prefix_upper_bound` | `cache.py` | 14 | 5 | 9 |
| `peek_prefix` (memory / disk / tiered) | `cache.py` | 47 | 31 | 16 |
| `/status/{symbol}` route + CORS | `main.py` | 37 | 4 | 33 |

These components hold about **225 executable lines**. About 20 of
them are fetch/alias logic moved out of the old `fetch_snapshot`, and
about 25 are `_cached`'s pre-existing body, so roughly **180 executable
lines are genuinely new**. The rest of the +404 is documentation, which
follows the project's convention of detailed docstrings (the endpoint
docstrings are also the OpenAPI `/docs`).

---

## 6. Test cases built

### Totals

| Suite | Before | After | New |
|---|---:|---:|---:|
| Offline, collected | 295 (294 passed, 1 skipped) | 360 (**359 passed**, 1 skipped) | **+65** |
| Live (`LIVE_YF=1`) | 24 | 29 | **+5** |

| File | Collected before | After | Notes |
|---|---:|---:|---|
| `tests/test_insights_endpoint.py` | 0 | 36 | new (31 functions, parametrised) |
| `tests/test_symbol_status.py` | 0 | 19 | new (12 functions, parametrised) |
| `tests/test_cache.py` | 53 | 63 | +10 `peek_prefix` unit tests; 3 tests' entry counts updated |
| `tests/test_live_yfinance.py` | 24 | 29 | +4 insights, +1 `/status/{symbol}` |
| `tests/test_snapshot_endpoint.py` | 9 | 9 | route-list test updated (now 3 `/stock` routes) |
| all other files | 233 | 233 | unchanged and passing |

### New tests, by area

**`/stock/{symbol}/insights`: shape and values** (`test_insights_endpoint.py`)
- exact body and key order (`ticker`, `symbol`, `asOf`, …), `X-Cache: MISS`, `Age: 0`
- large integers (`totalCash`, `totalDebt`) stay integers
- the snapshot is unchanged: no insights fields, no `asOf`, no `Age`
- ETF: 200 with every figure null
- uncovered stock: null `recommendation` / `priceTarget`, `financialHealth` kept (nulls per field)
- `"none"`, `"None"`, `"NONE"`, `" none "` → null; other keys (`strong_buy`) pass through
- NaN → null, and the body is strict JSON
- `currency` ≠ `financialCurrency` (TSM: USD / TWD)

**Errors and symbols**
- unknown symbol → 404 with no `X-Cache` or `Age`
- budget exhausted and nothing cached → 429
- Yahoo rate limit → 429; other failure → 502; never 500
- `BRK.B` → `BRK-B` dash retry (4 calls), and the snapshot entry is written by the same fetch

**One `.info` fetch, two entries**
- snapshot then insights, and insights then snapshot: 2 calls total, second is a HIT; exactly `AAPL:info` + `AAPL:insights`
- a watchlist view warms the insights (0 calls)
- insights outlive the snapshot entry (HIT after 5 min while the snapshot is a MISS)
- insights are refetched after 24 h
- the TTL setting is honoured, and is read from `MWL_INSIGHTS_TTL_SECONDS` (checked in a fresh interpreter)
- every `.info` fetch refreshes the insights (new values, `Age: 0`, no call of their own)
- a missing insights entry is refetched and the same fetch rewrites `AAPL:info`
- an unknown symbol is remembered in both entries for 10 min (never 24 h), and is picked up once listed
- stale insights served when the budget is gone (same body, original `asOf`, `Age` = real age)
- stale allowance enforced (24 h + 1 h, then 429)
- stale snapshot while the insights are still fresh
- 6 concurrent mixed snapshot and insights requests make 1 fetch (1 MISS, 5 HIT)
- cache disabled: `BYPASS`, `Age: 0`, nothing stored
- each entry keeps only the fields its builder reads, plus `fetchedAt`

**Data age and keys**
- `asOf` is the fetch time and is identical on HITs; `Age` grows (0 → 120)
- CORS exposes `X-Cache` and `Age` to the browser origin
- every key starts with its symbol (`AAPL:info`, `AAPL:insights`, `AAPL:chart:…`, `BRK.B:alias`)

**`GET /status/{symbol}`** (`test_symbol_status.py`)
- full view after a snapshot and a window: clocks, `ttlSeconds` 300 / 86400 / closed-window, `tiers`, chart window dates and bars
- nothing cached → 200 with empty sections; symbol upper-cased
- states follow the clock per entry (fresh → stale → not listed), independently for `info` and `insights`
- unknown symbol shown as `unknownSymbol: true` with the 10-min TTL
- learned alias shown (`yahooSymbol: "BRK-B"`); `BRK-B` is its own namespace
- isolation: `AAPL` never lists `AAPLX`, `AAP`, `AA:PL`, `AAPL.B` (whole-body comparison)
- colon collisions: `AA` never lists `AA:PL`, `AA:INFO`, `AA:INSIGHTS`, `AA:ALIAS`, `AA:CHART:1D:X:Y`
- after a restart entries show as `l2` only, and viewing does not promote them
- viewing makes no upstream call and changes nothing: budget, counters, L1 order, L2 `access_seq`
- cache disabled → `cacheEnabled: false`; global `/status` unchanged

**`cache.py` `peek_prefix`** (`test_cache.py`)
- `_prefix_upper_bound` range equals `startswith`
- memory and disk: exactly the prefix, fresh and stale; entries beyond the stale allowance left out but not deleted
- memory LRU order untouched (mixed-prefix case); disk `access_seq` untouched
- tiered: reports `tiers`, never promotes, counters unchanged; reports L1's entry when the tiers differ; a failing disk tier → memory-only, error counted

**Live (opt-in)**
- AAPL insights: shape, types and ordering of targets; served from the snapshot's fetch (HIT); `asOf` / `Age` recent
- VTI (ETF): 200 with nulls
- TSM: `financialCurrency` = TWD
- unknown ticker → 404
- `/status/MSFT` lists both entries with TTLs 300 / 86400

### Existing tests changed (all expected by the design)

| Test | Why |
|---|---|
| `test_snapshot_endpoint.py::test_openapi_lists_exactly_…_stock_routes` | a third `/stock` route (renamed `two` → `three`) |
| `test_cache.py::test_status_reports_cache_counters` | entries 2 → 3 (`info` + `insights` + window) |
| `test_cache.py::test_clear_cache_forgets_everything` | cleared 2 → 3 |
| `test_cache.py::test_delete_cache_empties_both_tiers_but_not_the_stored_state` | entries / cleared 2 → 3 |

No snapshot, history, watchlist, user or rate-limit test needed any change.

### How the tests were checked (mutation testing)

The code was broken on purpose in a scratch copy. Each break must fail at
least one test, and all do:

| Deliberate break | Caught by |
|---|---|
| a fetch writes only the requested kind | `test_dotted_share_class_is_retried_in_dash_form`, refresh tests |
| insights use the 5-min TTL | `test_insights_outlive_the_snapshot_entry` |
| unknown symbol cached for the kind's TTL (24 h) | `test_unknown_symbol_is_negatively_cached_in_both_entries` |
| per-entry lock instead of one per symbol | `test_concurrent_snapshot_and_insights_misses_make_one_fetch` |
| `asOf` = now instead of fetch time | `test_stale_insights_are_served_when_the_budget_is_gone` |
| no `Age` header | `test_insights_have_exact_shape_and_values` |
| insights entry missing `symbol` / `currency` | `test_insights_have_exact_shape_and_values` |
| status prefix without `:` (would list `AAPLX`) | `test_symbol_status.py` |
| status without exact-kind matching | `test_prefix_collision_via_a_colon_symbol_is_not_listed[AA:INFO]` |
| memory peek touches LRU | `test_peek_prefix_does_not_touch_memory_recency`, `test_viewing_makes_no_upstream_call_and_changes_nothing` |
| tiered peek promotes | `test_after_a_restart_entries_show_as_l2_only_and_viewing_does_not_promote` |
| CORS expose removed | `test_x_cache_and_age_are_readable_by_the_browser_frontend` |
| first round: `"none"` mapping, NaN cleaning, sharing, field projection | insights tests |

Three tests were strengthened after the first mutation run had exposed
blind spots: mixed-prefix LRU, whole-body isolation, `AA:INFO` collisions.
Another test was fixed after pyflakes showed it passing for the wrong
reason (a missing `sqlite3` import).

---

## 7. Verification performed

* Full offline suite: **359 passed, 30 skipped** (29 live + 1 pre-existing); pyflakes clean.
* Real `uvicorn` server, no network: routes listed in OpenAPI (v3.7.0);
  `/status/aapl` → empty view; `/stock/AAPL/insights` → JSON **502**
  (not 500) with `access-control-expose-headers: X-Cache, Age`.
* Real server with a stubbed yfinance, **across a process restart**:
  MISS (`Age 0`) → HIT (`Age 2`, same `asOf`) → snapshot HIT from the
  same fetch; after the restart, `/status/AAPL` showed both entries
  `fresh` on `["l2"]` with TTLs 300 / 86400, `/insights` was a HIT with
  the original `asOf`, and the read promoted the entry to `["l1","l2"]`.
* The maintainer ran the suite after the first round and reported it all
  passing. The live tests (`LIVE_YF=1`) still need to be run for this
  round; the sandbox used for the change has no network access.

---

## 8. Contract changes and deployment notes

* **`/stock/{symbol}/insights` gained `asOf`** (a new field): clients
  that assert an exact key set need updating.
* **New response header** `Age` on `/insights`; `X-Cache` and `Age` are
  now readable by browser scripts (CORS `expose_headers`).
* **New route** `GET /status/{symbol}` (open, read-only).
* **New setting** `MWL_INSIGHTS_TTL_SECONDS` (default 86400).
* **Cache keys changed** (`snapshot:` / `info:` / `chart:` / `alias:` →
  `{SYMBOL}:…`). No migration: old rows are never read and L2 sweeps
  them within ~25 h. The first request per symbol after the upgrade is
  a MISS.
* `/stock/{symbol}`, watchlists and `/historic` responses are **byte-for-byte
  unchanged**.

## 9. Deferred / follow-ups

* A cheaper price refresh: the chart endpoint (1 call) instead of
  `.info` (2 calls) for the 5-minute snapshot fields would roughly halve
  watchlist polling cost. It needs live validation (`chartPreviousClose`
  vs `previousClose`, unknown-symbol detection).
* A derived `upside` (mean target ÷ current price − 1).
* Analyst trend (`recommendationTrend`: monthly strong buy/buy/hold/sell counts), which is a different Yahoo module.
* `?include=insights` on the watchlist view; cheap now that the entry is cached.

## 10. How to run

```
pip install -r requirements-dev.txt
pytest                                            # 359 offline tests
LIVE_YF=1 pytest tests/test_live_yfinance.py -v   # 29 live tests (network, a few real requests)
uvicorn main:app --reload                         # then /docs, /stock/AAPL/insights, /status/AAPL
```
