"""
Portfolio endpoints: a user's record book of cash balances and stock
purchases ("lots").

    POST   /portfolio                       create            {userId, cash: {"USD": 1500}}
    GET    /portfolio/{id}                  view              -> cash, summary by currency, lots
    GET    /portfolio?userId=alice          the same, found by user (how a client learns the id)
    DELETE /portfolio/{id}                  delete the portfolio, its cash and its lots
    POST   /portfolio/{id}/lots             record a purchase {symbol, tradeDate, quantity, price, currency}

* One portfolio per registered user (`POST /user` first): an unknown
  userId is a 422, a second portfolio for the same user a 409.
* Cash is one balance per currency, set when the portfolio is created.
* A lot is one purchase; buying the same stock again is another lot.
  The symbol is taken as valid (trimmed and upper-cased only) and the
  price is per share in the lot's `currency`.
* The view's `summary` groups the lots by currency and then by symbol
  (quantity, cost basis, average cost), computed on every read from the
  stored lots; nothing is converted between currencies.

No route calls Yahoo - a portfolio is what the user recorded, not priced
- so none of them spends upstream budget, and every write returns what
was stored. The store is two tables in the SQLite state database
(portfolio_store.py, state_db.py; `MWL_STATE_DB`).
"""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Dict, Iterable

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel, Field, field_validator

from portfolio_store import (
    DuplicatePortfolio,
    Lot,
    Portfolio,
    PortfolioNotFound,
    clean_amount,
    clean_cash,
    clean_currency,
)
from stores import portfolios as store, users
from user_router import clean_user_id
from user_store import UserNotFound

router = APIRouter(prefix="/portfolio", tags=["Portfolio"])

MAX_SYMBOL_LENGTH = 20  # as for watchlists
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_AVERAGE_COST_STEP = Decimal("0.000001")  # averageCost is rounded to 6 decimal places


# --------------------------------------------------------------------------
# Request models
# --------------------------------------------------------------------------
class PortfolioCreate(BaseModel):
    userId: str = Field(..., description="Owner of the portfolio; must be registered with POST /user.")
    cash: Dict[str, Decimal] = Field(
        default_factory=dict,
        description='Cash balance per currency, e.g. {"USD": 1500.00, "EUR": 250}. Amounts must be 0 or more.',
    )

    @field_validator("userId")
    @classmethod
    def _user_id(cls, value: str) -> str:
        return clean_user_id(value)

    @field_validator("cash")
    @classmethod
    def _cash(cls, value: Dict[str, Decimal]) -> Dict[str, Decimal]:
        return dict(clean_cash(value))


class LotCreate(BaseModel):
    symbol: str = Field(..., description="The stock bought, e.g. \"AAPL\" or \"SAP.DE\"; taken as valid.")
    tradeDate: str = Field(..., description="The purchase date, YYYY-MM-DD.")
    quantity: Decimal = Field(..., description="Shares bought; fractional shares are allowed. Greater than 0.")
    price: Decimal = Field(..., description="Price per share in `currency`. Greater than 0.")
    currency: str = Field(..., description="3-letter code of the price's currency, e.g. \"USD\".")

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, value: str) -> str:
        value = value.strip().upper()
        if not value:
            raise ValueError("symbol must not be blank")
        if len(value) > MAX_SYMBOL_LENGTH:
            raise ValueError(f"symbol is longer than {MAX_SYMBOL_LENGTH} characters")
        return value

    @field_validator("tradeDate")
    @classmethod
    def _trade_date(cls, value: str) -> str:
        value = value.strip()
        try:
            if not _ISO_DATE.match(value):
                raise ValueError
            date.fromisoformat(value)
        except ValueError:
            raise ValueError(f"tradeDate '{value}' must be a date in the form YYYY-MM-DD") from None
        return value

    @field_validator("quantity")
    @classmethod
    def _quantity(cls, value: Decimal) -> Decimal:
        return clean_amount(value, "quantity", allow_zero=False)

    @field_validator("price")
    @classmethod
    def _price(cls, value: Decimal) -> Decimal:
        return clean_amount(value, "price", allow_zero=False)

    @field_validator("currency")
    @classmethod
    def _currency(cls, value: str) -> str:
        return clean_currency(value)


# --------------------------------------------------------------------------
# Responses
# --------------------------------------------------------------------------
def _money(value: Decimal) -> float:
    """Prices, cash and costs as JSON numbers (always with a fraction, like
    the snapshot's prices: 200 -> 200.0)."""
    return float(value)


def _quantity(value: Decimal) -> int | float:
    """Share counts as JSON numbers: whole counts as integers, fractional
    shares as decimals."""
    return int(value) if value == value.to_integral_value() else float(value)


def _cash(portfolio: Portfolio) -> dict:
    return {code: _money(amount) for code, amount in portfolio.cash.items()}


def _lot(lot: Lot) -> dict:
    return {
        "lotId": lot.id,
        "symbol": lot.symbol,
        "tradeDate": lot.trade_date.isoformat(),
        "quantity": _quantity(lot.quantity),
        "price": _money(lot.price),
        "currency": lot.currency,
    }


def summarize(lots: Iterable[Lot]) -> dict:
    """The lots grouped by currency, then by symbol, both in alphabetical
    order:

        {"USD": {"costBasis": 2750.0,
                 "positions": [{"symbol": "AAPL", "quantity": 15, "averageCost": 183.333333,
                                "costBasis": 2750.0, "lotCount": 2}]}}

    costBasis = sum(quantity x price); averageCost = costBasis / quantity,
    rounded half-even to 6 decimal places - the only rounded figure. The
    arithmetic is Decimal with enough precision to be exact for every
    value the store accepts. No currency conversion."""
    groups: Dict[str, Dict[str, list]] = {}
    with localcontext() as ctx:
        ctx.prec = 60
        for lot in lots:
            totals = groups.setdefault(lot.currency, {}).setdefault(lot.symbol, [Decimal(0), Decimal(0), 0])
            totals[0] += lot.quantity
            totals[1] += lot.quantity * lot.price
            totals[2] += 1
        summary = {}
        for currency in sorted(groups):
            positions = []
            currency_cost = Decimal(0)
            for symbol in sorted(groups[currency]):
                quantity, cost, count = groups[currency][symbol]
                currency_cost += cost
                positions.append({
                    "symbol": symbol,
                    "quantity": _quantity(quantity),
                    "averageCost": _money((cost / quantity).quantize(_AVERAGE_COST_STEP, rounding=ROUND_HALF_EVEN)),
                    "costBasis": _money(cost),
                    "lotCount": count,
                })
            summary[currency] = {"costBasis": _money(currency_cost), "positions": positions}
    return summary


def _view(portfolio: Portfolio) -> dict:
    return {
        "portfolioId": portfolio.id,
        "userId": portfolio.user_id,
        "cash": _cash(portfolio),
        "summary": summarize(portfolio.lots),
        "lotCount": len(portfolio.lots),
        "lots": [_lot(lot) for lot in portfolio.lots],
    }


_ID_PATH = Path(..., description="The portfolioId returned by POST /portfolio (or GET /portfolio?userId=).")


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@router.post("", status_code=201)
def create_portfolio(body: PortfolioCreate):
    """Create the portfolio of a registered user, with its cash balances.
    No upstream calls.

    Request::

        {"userId": "alice", "cash": {"USD": 1500.00, "EUR": 250}}

    Response (201)::

        {"portfolioId": "Pf3kQ9xZ", "userId": "alice", "cash": {"EUR": 250.0, "USD": 1500.0}}

    * One portfolio per user: 409 if the user already has one.
    * `userId` must exist (`POST /user`), else 422; it is matched
      case-insensitively and echoed as registered.
    * `cash` is optional (default `{}`): 3-letter currency codes
      (upper-cased; `usd` and `USD` together are a 422) and amounts of 0
      or more, at most 8 decimal places. Cash is set here only.
    """
    try:
        user = users.get(body.userId)
    except UserNotFound as exc:
        raise HTTPException(
            status_code=422, detail=f"userId '{body.userId}' does not exist; register it with POST /user first."
        ) from exc
    try:
        portfolio = store.create(user.id, body.cash)
    except DuplicatePortfolio as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"portfolioId": portfolio.id, "userId": portfolio.user_id, "cash": _cash(portfolio)}


@router.get("")
def get_portfolio_for_user(user_id: str = Query(..., alias="userId", description="A registered userId.")):
    """The user's portfolio - the same response as `GET /portfolio/{id}`;
    this is how a client finds the portfolioId of a user. No upstream calls.

    * 404 if the user is not registered or has no portfolio; 422 without
      `userId`. `userId` is matched case-insensitively.
    """
    try:
        user = users.get(user_id)
    except UserNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        return _view(store.get_for_user(user.id))
    except PortfolioNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/{portfolio_id}")
def get_portfolio(portfolio_id: str = _ID_PATH):
    """The portfolio: cash, a summary of the positions by currency, and
    every recorded lot. No upstream calls.

    Response::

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
            {"lotId": "a1B2c3D4", "symbol": "AAPL", "tradeDate": "2024-03-01", "quantity": 10,
             "price": 175.0, "currency": "USD"},
            ...
          ]
        }

    * `summary`: lots grouped by currency, then symbol (both alphabetical);
      `costBasis` = sum of quantity x price, `averageCost` = costBasis /
      quantity rounded to 6 decimal places. No currency conversion. `{}`
      when there are no lots.
    * `lots`: by trade date, then in the order they were recorded.
    * 404 for an unknown portfolioId.
    """
    try:
        return _view(store.get(portfolio_id))
    except PortfolioNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/{portfolio_id}")
def delete_portfolio(portfolio_id: str = _ID_PATH):
    """Delete the portfolio, its cash and all its lots. The user can then
    create a new one. 200 with `{"portfolioId": ..., "deleted": true}`;
    404 if there is no such portfolio."""
    try:
        portfolio = store.delete(portfolio_id)
    except PortfolioNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"portfolioId": portfolio.id, "deleted": True}


@router.post("/{portfolio_id}/lots", status_code=201)
def add_lot(body: LotCreate, portfolio_id: str = _ID_PATH):
    """Record a purchase. Buying the same stock again - at the same or a
    different price - is another lot. No upstream calls.

    Request::

        {"symbol": "aapl", "tradeDate": "2025-01-15", "quantity": 5, "price": 200.00, "currency": "usd"}

    Response (201)::

        {"lotId": "e5F6g7H8", "portfolioId": "Pf3kQ9xZ", "symbol": "AAPL", "tradeDate": "2025-01-15",
         "quantity": 5, "price": 200.0, "currency": "USD"}

    * `symbol` is taken as valid: trimmed and upper-cased only (at most 20
      characters).
    * `tradeDate` is `YYYY-MM-DD`; `quantity` and `price` are greater than
      0 with at most 8 decimal places; `currency` is a 3-letter code
      (upper-cased) and required.
    * 404 for an unknown portfolioId; 422 for invalid input.
    """
    try:
        lot = store.add_lot(
            portfolio_id,
            symbol=body.symbol,
            trade_date=date.fromisoformat(body.tradeDate),
            quantity=body.quantity,
            price=body.price,
            currency=body.currency,
        )
    except PortfolioNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    body = _lot(lot)
    return {"lotId": body.pop("lotId"), "portfolioId": lot.portfolio_id, **body}
