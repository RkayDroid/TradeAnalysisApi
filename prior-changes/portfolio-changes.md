# Portfolio: change summary

| | |
|---|---|
| **Scope** | New `POST` / `GET` / `DELETE /portfolio`, `GET /portfolio?userId=`, `POST /portfolio/{id}/lots`; portfolio counts in `/status` |
| **API version** | 3.10.0 → **3.11.0** |
| **Tests** | 438 → **535** offline tests passing (+97, all in `tests/test_portfolio.py`); report in `test-reports/portfolio-test-report.md` |
| **New files** | `portfolio_store.py`, `portfolio_router.py`, `tests/test_portfolio.py` |
| **Changed** | `stores.py` (store singleton, `/status` counts), `main.py` (router, version), `state_db.py` (docstring), `tests/conftest.py` (reset portfolios per test), `tests/test_cache.py` (`/status` state now has portfolio counts), README |
| **Unchanged** | every existing route and response except `/status` → `state`; the state database schema version (1) |

---

## 1. The use case

> A portfolio is the record book for the stocks you own and any cash
> balance you have. Record a purchase (stock, date, price, quantity);
> record the same stock again later at the same or a different price;
> hold zero or more stocks. Persist it in SQLite the same way as
> watchlists.

## 2. Decisions

The design went through three review rounds, which removed most of the
first draft (market valuation, names, editing, multiple portfolios).

| # | Question | Decision |
|---|---|---|
| 1 | Portfolios per user | **One**: `UNIQUE (user_key)` in the table, so a second `POST` → `409` |
| 2 | Cash | **A balance the user states**, set at creation only. A purchase does not reduce it |
| 3 | Cash currencies | **One balance per currency**, `{"USD": 1500, "EUR": 250}`, stored as a JSON column |
| 4 | Currency of a lot's price | **Required on each lot**. We never ask Yahoo, so there is nothing to infer it from, and the summary groups by it |
| 5 | Money type | **`Decimal`**, stored as TEXT. Responses use JSON numbers |
| 6 | Symbol check when writing | **None**: the symbol is assumed valid and only trimmed and upper-cased |
| 7 | What writes return | **The stored record**. No route calls Yahoo |
| 8 | Where ids go | **In the path**, as the routes were defined; `GET /portfolio?userId=` finds a user's id |
| 9 | Schema version | **No bump**: the change only adds new tables (`CREATE TABLE IF NOT EXISTS`), and an older state file opens unchanged (tested) |
| 10 | `DELETE` | **Deletes the portfolio, its cash and its lots** (`ON DELETE CASCADE`); the user can create a new one |
| 11 | Summary | **Grouped by currency, then symbol**: quantity, cost basis, average cost (half-even, 6 places), lot count. No currency conversion, no market value |

Added during implementation, within those decisions:

* **Amount bounds**: below 10¹², at most 8 decimal places. This keeps
  every product and sum in the summary exact in `Decimal` (computed at 60
  digits) and readable as a JSON number. Without it, a lot priced at
  about 1e55 or more is accepted and then every `GET` of that portfolio
  fails with `500` (verified); now such input is a `422`.
* **`tradeDate` must be a `YYYY-MM-DD` string**: pydantic's `date` type
  would accept `0` as 1970-01-01 and a Unix timestamp such as
  `1736899200` as 2025-01-15.
* **Number format in responses**: prices, cash and costs are always sent
  with a fraction (`200.0`), like the snapshot's prices; whole share
  counts are sent as integers (`15`).

## 3. API

```
POST   /portfolio                  {userId, cash?}                                  → 201 {portfolioId, userId, cash}
GET    /portfolio/{portfolioId}                                                     → 200 {portfolioId, userId, cash, summary, lotCount, lots}
GET    /portfolio?userId=alice                                                      → 200 same body
DELETE /portfolio/{portfolioId}                                                     → 200 {portfolioId, deleted: true}
POST   /portfolio/{portfolioId}/lots  {symbol, tradeDate, quantity, price, currency} → 201 {lotId, portfolioId, symbol, tradeDate, quantity, price, currency}
```

See README §7 for full examples and error codes. Upstream cost of every
route: **0**.

## 4. Storage

```sql
portfolios     (id PK, user_key UNIQUE, user_id, cash JSON, created_at)
portfolio_lots (id PK, portfolio_id FK → portfolios ON DELETE CASCADE,
                symbol, trade_date, quantity, price, currency, created_at)
               INDEX (portfolio_id, trade_date)
```

## 5. Not in this version (deliberately)

* changing cash after creation;
* editing or removing a single lot (the only correction is deleting the
  whole portfolio);
* sells / realised gains, dividends, fees, stock splits;
* market value, unrealised gains, currency conversion.
