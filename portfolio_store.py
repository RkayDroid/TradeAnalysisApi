"""
Persistence for portfolios: two tables in the SQLite state database
(``state_db.py``), so portfolios survive restarts.

A portfolio is a user's record book: cash balances per currency and the
stock purchases ("lots") they have made. Nothing here is priced against
Yahoo - the store keeps exactly what the user recorded.

* ``portfolios``: one row per portfolio. ``user_key`` is UNIQUE, so a
  user has at most one portfolio - a constraint in the table, not a scan
  a new code path could forget. Cash is a JSON object ``{currency:
  amount}`` (amounts as Decimal strings), set when the portfolio is
  created.
* ``portfolio_lots``: one row per purchase (symbol, trade date, quantity,
  price, currency). Buying the same stock again is another row. The
  foreign key has ``ON DELETE CASCADE`` (``StateDatabase`` turns
  ``foreign_keys`` on), so deleting a portfolio removes its lots in the
  same statement.

Money and quantities are ``Decimal`` in Python and TEXT in SQLite, so
nothing drifts the way binary floats do (``0.1 + 0.2``).

Same shape as the other stores: one connection and one lock (shared
with the user and watchlist stores) serialise every operation, records
are frozen, every write goes through a method that checks the
invariants, and ``PortfolioStore`` is the interface the API depends on.
The tables are new and only added, so the state database's schema
version is unchanged.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Callable, List, Mapping, Optional, Tuple

from state_db import StateDatabase
from user_store import user_key
from watchlist_store import new_short_id

_CURRENCY = re.compile(r"^[A-Z]{3}$")

# Bounds that keep every figure (and the summary's products and sums)
# well inside Decimal's arithmetic and readable as a JSON number.
MAX_AMOUNT = Decimal("1e12")
MAX_DECIMAL_PLACES = 8


class PortfolioNotFound(LookupError):
    """No portfolio with the given id, or none for the given user."""

    def __init__(self, portfolio_id: Optional[str] = None, user_id: Optional[str] = None):
        self.portfolio_id = portfolio_id
        self.user_id = user_id
        if user_id is not None:
            message = f"User {user_id} has no portfolio."
        else:
            message = f"Portfolio {portfolio_id} not found."
        super().__init__(message)


class DuplicatePortfolio(ValueError):
    """The user already has a portfolio (one per user)."""

    def __init__(self, user_id: str):
        self.user_id = user_id
        super().__init__(f"User {user_id} already has a portfolio.")


# --------------------------------------------------------------------------
# Value rules, shared with the router's request models
# --------------------------------------------------------------------------
def clean_currency(code: str) -> str:
    """An ISO-4217-shaped currency code: trimmed, upper-cased, 3 letters."""
    cleaned = code.strip().upper()
    if not _CURRENCY.match(cleaned):
        raise ValueError(f"currency '{code}' must be a 3-letter code such as USD")
    return cleaned


def clean_amount(value: Decimal, name: str, allow_zero: bool) -> Decimal:
    """A finite Decimal, > 0 (or >= 0 with `allow_zero`), below MAX_AMOUNT,
    with at most MAX_DECIMAL_PLACES decimal places."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite number")
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f"{name} must be {'zero or more' if allow_zero else 'greater than 0'}")
    if value >= MAX_AMOUNT:
        raise ValueError(f"{name} must be less than {MAX_AMOUNT:,.0f}")
    if value.as_tuple().exponent < -MAX_DECIMAL_PLACES:
        raise ValueError(f"{name} has more than {MAX_DECIMAL_PLACES} decimal places")
    return value


def clean_cash(cash: Mapping[str, Decimal]) -> Tuple[Tuple[str, Decimal], ...]:
    """Cash balances as sorted (currency, amount) pairs; currencies are
    normalised and must be unique after normalising ('usd' and 'USD' are
    the same currency)."""
    cleaned = {}
    for raw_code, amount in cash.items():
        code = clean_currency(raw_code)
        if code in cleaned:
            raise ValueError(f"currency '{code}' appears more than once")
        cleaned[code] = clean_amount(amount, f"cash {code}", allow_zero=True)
    return tuple(sorted(cleaned.items()))


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Lot:
    """One recorded purchase. `price` is per share, in `currency`."""

    id: str
    portfolio_id: str
    symbol: str
    trade_date: date
    quantity: Decimal
    price: Decimal
    currency: str
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class Portfolio:
    """A stored portfolio with its lots, ordered by trade date and then by
    the order they were recorded. `cash` is a read-only {currency: amount}
    mapping, sorted by currency."""

    id: str
    user_id: str
    cash: Mapping[str, Decimal] = field(default_factory=lambda: MappingProxyType({}), hash=False)
    lots: Tuple[Lot, ...] = ()
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class PortfolioStore:
    """What the API needs from a portfolio repository."""

    def create(self, user_id: str, cash: Mapping[str, Decimal]) -> Portfolio:
        raise NotImplementedError

    def get(self, portfolio_id: str) -> Portfolio:
        raise NotImplementedError

    def get_for_user(self, user_id: str) -> Portfolio:
        raise NotImplementedError

    def delete(self, portfolio_id: str) -> Portfolio:
        """Delete the portfolio, its cash and all its lots."""
        raise NotImplementedError

    def add_lot(
        self, portfolio_id: str, symbol: str, trade_date: date, quantity: Decimal, price: Decimal, currency: str
    ) -> Lot:
        raise NotImplementedError


class SqlitePortfolioStore(PortfolioStore):
    """Table-backed store. Thread-safe through the database's lock.
    `id_fn` and `time_fn` are injectable for tests."""

    _PORTFOLIO_COLUMNS = "id, user_id, cash, created_at"
    _LOT_COLUMNS = "id, portfolio_id, symbol, trade_date, quantity, price, currency, created_at"

    def __init__(
        self,
        db: StateDatabase,
        id_fn: Callable[[], str] = new_short_id,
        time_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._db = db
        self._new_id = id_fn
        self._now = time_fn
        with db.lock:
            db.conn.execute(
                """CREATE TABLE IF NOT EXISTS portfolios (
                       id TEXT PRIMARY KEY,
                       user_key TEXT NOT NULL UNIQUE,
                       user_id TEXT NOT NULL,
                       cash TEXT NOT NULL,
                       created_at TEXT NOT NULL
                   )"""
            )
            db.conn.execute(
                """CREATE TABLE IF NOT EXISTS portfolio_lots (
                       id TEXT PRIMARY KEY,
                       portfolio_id TEXT NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
                       symbol TEXT NOT NULL,
                       trade_date TEXT NOT NULL,
                       quantity TEXT NOT NULL,
                       price TEXT NOT NULL,
                       currency TEXT NOT NULL,
                       created_at TEXT NOT NULL
                   )"""
            )
            db.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_portfolio_lots ON portfolio_lots(portfolio_id, trade_date)"
            )

    # -- helpers (call with the lock held) ---------------------------------
    @staticmethod
    def _row_to_lot(row) -> Lot:
        lot_id, portfolio_id, symbol, trade_date, quantity, price, currency, created_at = row
        return Lot(
            id=lot_id,
            portfolio_id=portfolio_id,
            symbol=symbol,
            trade_date=date.fromisoformat(trade_date),
            quantity=Decimal(quantity),
            price=Decimal(price),
            currency=currency,
            created_at=datetime.fromisoformat(created_at),
        )

    def _load(self, row) -> Portfolio:
        portfolio_id, user_id, cash, created_at = row
        lot_rows = self._db.conn.execute(
            f"SELECT {self._LOT_COLUMNS} FROM portfolio_lots WHERE portfolio_id = ? ORDER BY trade_date, rowid",
            (portfolio_id,),
        ).fetchall()
        return Portfolio(
            id=portfolio_id,
            user_id=user_id,
            cash=MappingProxyType({code: Decimal(amount) for code, amount in json.loads(cash).items()}),
            lots=tuple(self._row_to_lot(lot_row) for lot_row in lot_rows),
            created_at=datetime.fromisoformat(created_at),
        )

    def _require(self, portfolio_id: str) -> Portfolio:
        row = self._db.conn.execute(
            f"SELECT {self._PORTFOLIO_COLUMNS} FROM portfolios WHERE id = ?", (portfolio_id,)
        ).fetchone()
        if row is None:
            raise PortfolioNotFound(portfolio_id=portfolio_id)
        return self._load(row)

    def _unused_id(self, table: str) -> str:
        for _ in range(100):
            candidate = self._new_id()
            if self._db.conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (candidate,)).fetchone() is None:
                return candidate
        raise RuntimeError(f"could not allocate a unique id in {table}")  # pragma: no cover

    # -- PortfolioStore -----------------------------------------------------
    def create(self, user_id: str, cash: Mapping[str, Decimal] = MappingProxyType({})) -> Portfolio:
        user_id = user_id.strip()
        if not user_id:
            raise ValueError("user id must be non-empty")
        balances = clean_cash(cash)
        with self._db.lock:
            now = self._now()
            portfolio_id = self._unused_id("portfolios")
            try:
                self._db.conn.execute(
                    "INSERT INTO portfolios (id, user_key, user_id, cash, created_at) VALUES (?, ?, ?, ?, ?)",
                    (portfolio_id, user_key(user_id), user_id,
                     json.dumps({code: str(amount) for code, amount in balances}), now.isoformat()),
                )
            except sqlite3.IntegrityError:  # UNIQUE(user_key): one portfolio per user
                raise DuplicatePortfolio(user_id) from None
            return self._require(portfolio_id)

    def get(self, portfolio_id: str) -> Portfolio:
        with self._db.lock:
            return self._require(portfolio_id)

    def get_for_user(self, user_id: str) -> Portfolio:
        """The portfolio of `user_id` in any case/spacing."""
        with self._db.lock:
            row = self._db.conn.execute(
                f"SELECT {self._PORTFOLIO_COLUMNS} FROM portfolios WHERE user_key = ?", (user_key(user_id),)
            ).fetchone()
            if row is None:
                raise PortfolioNotFound(user_id=user_id.strip())
            return self._load(row)

    def delete(self, portfolio_id: str) -> Portfolio:
        """Delete the portfolio; its lots go with it (ON DELETE CASCADE), in
        one statement."""
        with self._db.lock:
            item = self._require(portfolio_id)
            self._db.conn.execute("DELETE FROM portfolios WHERE id = ?", (portfolio_id,))
            return item

    def add_lot(
        self, portfolio_id: str, symbol: str, trade_date: date, quantity: Decimal, price: Decimal, currency: str
    ) -> Lot:
        symbol = symbol.strip().upper()
        if not symbol:
            raise ValueError("symbol must be non-empty")
        if not isinstance(trade_date, date) or isinstance(trade_date, datetime):
            raise ValueError("trade date must be a date")
        quantity = clean_amount(quantity, "quantity", allow_zero=False)
        price = clean_amount(price, "price", allow_zero=False)
        currency = clean_currency(currency)
        with self._db.lock:
            self._require(portfolio_id)
            lot = Lot(
                id=self._unused_id("portfolio_lots"),
                portfolio_id=portfolio_id,
                symbol=symbol,
                trade_date=trade_date,
                quantity=quantity,
                price=price,
                currency=currency,
                created_at=self._now(),
            )
            try:
                self._db.conn.execute(
                    f"INSERT INTO portfolio_lots ({self._LOT_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (lot.id, portfolio_id, symbol, trade_date.isoformat(), str(quantity), str(price), currency,
                     lot.created_at.isoformat()),
                )
            except sqlite3.IntegrityError:  # the portfolio was deleted by another process meanwhile
                raise PortfolioNotFound(portfolio_id=portfolio_id) from None
            return lot

    # -- maintenance ----------------------------------------------------------
    def clear(self) -> int:
        """Drop every portfolio and, by cascade, every lot (tests). Returns
        how many portfolios were removed."""
        with self._db.lock:
            return self._db.conn.execute("DELETE FROM portfolios").rowcount

    def lot_count(self) -> int:
        return self._db.table_count("portfolio_lots")

    def __len__(self) -> int:
        return self._db.table_count("portfolios")
