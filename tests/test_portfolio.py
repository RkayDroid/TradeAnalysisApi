"""Tests for the portfolio API (POST/GET/DELETE /portfolio, POST
/portfolio/{id}/lots) and the SQLite store behind it (the session's
in-memory database, plus file-backed ones for the persistence tests)."""

import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

import stock_router
import stores
from portfolio_router import summarize
from portfolio_store import (
    DuplicatePortfolio,
    Lot,
    PortfolioNotFound,
    SqlitePortfolioStore,
)
from state_db import SCHEMA_VERSION, StateDatabase
from user_store import SqliteUserStore
from watchlist_store import ID_LENGTH, SqliteWatchlistStore

SHORT_ID = re.compile(rf"^[A-Za-z0-9]{{{ID_LENGTH}}}$")


def _create(client, user="u1", cash=None):
    body = {"userId": user} if cash is None else {"userId": user, "cash": cash}
    resp = client.post("/portfolio", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _lot(client, portfolio_id, symbol="AAPL", trade_date="2025-01-15", quantity=5, price=200.0, currency="USD"):
    resp = client.post(
        f"/portfolio/{portfolio_id}/lots",
        json={"symbol": symbol, "tradeDate": trade_date, "quantity": quantity, "price": price, "currency": currency},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _design_example(client):
    """The portfolio used in the design notes: cash in two currencies, two
    AAPL lots (recorded out of date order) and one SAP.DE lot."""
    pid = _create(client, cash={"USD": 1500.00, "EUR": 250})["portfolioId"]
    later = _lot(client, pid, "AAPL", "2025-01-15", 5, 200.00, "USD")
    earlier = _lot(client, pid, "aapl", "2024-03-01", 10, 175, "usd")
    sap = _lot(client, pid, "SAP.DE", "2025-06-02", 8, 190.50, "EUR")
    return pid, earlier, later, sap


@pytest.fixture
def no_upstream(monkeypatch):
    """Any attempt to reach Yahoo fails the test."""

    def boom(*args, **kwargs):
        raise AssertionError("a portfolio route called Yahoo")

    monkeypatch.setattr(stock_router.yf, "Ticker", boom)
    monkeypatch.setattr(stock_router.yf, "screen", boom)
    return stock_router._limiter.remaining()


# ==========================================================================
# POST /portfolio
# ==========================================================================
def test_create_returns_the_id_the_user_and_the_cash(client):
    resp = client.post("/portfolio", json={"userId": "u1", "cash": {"USD": 1500.00, "EUR": 250}})

    assert resp.status_code == 201
    body = resp.json()
    assert set(body) == {"portfolioId", "userId", "cash"}
    assert SHORT_ID.match(body["portfolioId"])
    assert body["userId"] == "u1"
    assert body["cash"] == {"EUR": 250.0, "USD": 1500.0}
    assert list(body["cash"]) == ["EUR", "USD"]  # sorted by currency


def test_create_without_cash_has_no_balances(client):
    body = _create(client)
    assert body["cash"] == {}


def test_create_normalises_currency_codes_and_keeps_zero_balances(client):
    body = _create(client, cash={" usd ": 10, "Eur": 0})
    assert body["cash"] == {"EUR": 0.0, "USD": 10.0}


def test_create_keeps_cash_exact(client, empty_stores):
    pid = _create(client, cash={"USD": 0.1, "EUR": "1234567.12345678"})["portfolioId"]

    assert client.get(f"/portfolio/{pid}").json()["cash"] == {"EUR": 1234567.12345678, "USD": 0.1}
    assert dict(empty_stores.portfolios.get(pid).cash) == {"EUR": Decimal("1234567.12345678"), "USD": Decimal("0.1")}


def test_create_matches_the_user_case_insensitively_and_echoes_the_registered_id(client):
    client.post("/user", json={"userId": "Alice"})

    body = _create(client, user=" ALICE ")

    assert body["userId"] == "Alice"


def test_create_for_an_unregistered_user_is_422_and_stores_nothing(client, empty_stores):
    resp = client.post("/portfolio", json={"userId": "ghost", "cash": {"USD": 1}})

    assert resp.status_code == 422
    assert "register it with POST /user" in resp.json()["detail"]
    assert len(empty_stores.portfolios) == 0


@pytest.mark.parametrize("again", ["u1", "U1", " u1 "])
def test_a_second_portfolio_for_the_same_user_is_409(client, again):
    first = _create(client, cash={"USD": 100})

    resp = client.post("/portfolio", json={"userId": again, "cash": {"USD": 5}})

    assert resp.status_code == 409
    assert resp.json()["detail"] == "User u1 already has a portfolio."
    assert client.get(f"/portfolio/{first['portfolioId']}").json()["cash"] == {"USD": 100.0}  # untouched


def test_different_users_each_get_their_own_portfolio(client):
    a = _create(client, user="u1")
    b = _create(client, user="u2")
    assert a["portfolioId"] != b["portfolioId"]


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({}, "userId"),
        ({"userId": "  "}, "blank"),
        ({"userId": "a b"}, "whitespace"),
        ({"userId": "u1", "cash": None}, "cash"),
        ({"userId": "u1", "cash": ["USD", 1]}, "cash"),
        ({"userId": "u1", "cash": {"US": 1}}, "3-letter code"),
        ({"userId": "u1", "cash": {"USDX": 1}}, "3-letter code"),
        ({"userId": "u1", "cash": {"U$D": 1}}, "3-letter code"),
        ({"userId": "u1", "cash": {"": 1}}, "3-letter code"),
        ({"userId": "u1", "cash": {"usd": 1, "USD": 2}}, "more than once"),
        ({"userId": "u1", "cash": {"USD": -0.01}}, "zero or more"),
        ({"userId": "u1", "cash": {"USD": "NaN"}}, "finite"),
        ({"userId": "u1", "cash": {"USD": "Infinity"}}, "finite"),
        ({"userId": "u1", "cash": {"USD": True}}, "cash"),
        ({"userId": "u1", "cash": {"USD": "lots"}}, "cash"),
        ({"userId": "u1", "cash": {"USD": "0.123456789"}}, "decimal places"),
        ({"userId": "u1", "cash": {"USD": 1e12}}, "less than"),
    ],
)
def test_create_rejects_invalid_input_with_422(client, empty_stores, payload, fragment):
    resp = client.post("/portfolio", json=payload)

    assert resp.status_code == 422, resp.text
    assert fragment in resp.text
    assert len(empty_stores.portfolios) == 0


# ==========================================================================
# POST /portfolio/{id}/lots
# ==========================================================================
def test_add_lot_returns_the_stored_lot(client):
    pid = _create(client)["portfolioId"]

    resp = client.post(
        f"/portfolio/{pid}/lots",
        json={"symbol": " aapl ", "tradeDate": "2025-01-15", "quantity": 5, "price": 200.00, "currency": "usd"},
    )

    assert resp.status_code == 201
    body = resp.json()
    assert list(body) == ["lotId", "portfolioId", "symbol", "tradeDate", "quantity", "price", "currency"]
    assert SHORT_ID.match(body["lotId"])
    assert {k: v for k, v in body.items() if k != "lotId"} == {
        "portfolioId": pid, "symbol": "AAPL", "tradeDate": "2025-01-15",
        "quantity": 5, "price": 200.0, "currency": "USD",
    }
    # whole share counts are integers, prices always carry a fraction
    assert json.loads(resp.text)["quantity"] == 5 and isinstance(json.loads(resp.text)["quantity"], int)
    assert isinstance(json.loads(resp.text)["price"], float)


def test_add_lot_accepts_fractional_shares_and_numeric_strings(client):
    pid = _create(client)["portfolioId"]

    body = _lot(client, pid, quantity="0.125", price="1234.5678")

    assert body["quantity"] == 0.125 and body["price"] == 1234.5678


def test_buying_the_same_stock_again_is_another_lot(client):
    pid = _create(client)["portfolioId"]

    first = _lot(client, pid, "AAPL", "2025-01-15", 5, 200.0)
    same_again = _lot(client, pid, "AAPL", "2025-01-15", 5, 200.0)
    other_price = _lot(client, pid, "AAPL", "2025-02-03", 2, 215.5)

    assert len({first["lotId"], same_again["lotId"], other_price["lotId"]}) == 3
    view = client.get(f"/portfolio/{pid}").json()
    assert view["lotCount"] == 3
    assert [lot["lotId"] for lot in view["lots"]] == [first["lotId"], same_again["lotId"], other_price["lotId"]]


def test_the_symbol_is_taken_as_given_without_asking_yahoo(client, no_upstream):
    pid = _create(client)["portfolioId"]

    body = _lot(client, pid, symbol="nosuchticker")

    assert body["symbol"] == "NOSUCHTICKER"


def test_add_lot_to_an_unknown_portfolio_is_404(client, empty_stores):
    resp = client.post(
        "/portfolio/nope1234/lots",
        json={"symbol": "AAPL", "tradeDate": "2025-01-15", "quantity": 1, "price": 1, "currency": "USD"},
    )

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Portfolio nope1234 not found."
    assert empty_stores.portfolios.lot_count() == 0


_GOOD_LOT = {"symbol": "AAPL", "tradeDate": "2025-01-15", "quantity": 5, "price": 200.0, "currency": "USD"}


@pytest.mark.parametrize(
    "change, fragment",
    [
        ({"symbol": None}, "symbol"),
        ({"tradeDate": None}, "tradeDate"),
        ({"quantity": None}, "quantity"),
        ({"price": None}, "price"),
        ({"currency": None}, "currency"),  # required: no default currency to fall back on
        ({"symbol": "   "}, "blank"),
        ({"symbol": "X" * 21}, "longer than 20"),
        ({"tradeDate": "2025-1-5"}, "YYYY-MM-DD"),
        ({"tradeDate": "20250115"}, "YYYY-MM-DD"),
        ({"tradeDate": "2025-02-30"}, "YYYY-MM-DD"),
        ({"tradeDate": "15/01/2025"}, "YYYY-MM-DD"),
        ({"tradeDate": "2025-01-15T10:00:00"}, "YYYY-MM-DD"),
        ({"tradeDate": 0}, "tradeDate"),
        ({"quantity": 0}, "greater than 0"),
        ({"quantity": -3}, "greater than 0"),
        ({"quantity": "0.000000001"}, "decimal places"),
        ({"quantity": "NaN"}, "finite"),
        ({"quantity": True}, "quantity"),
        ({"price": 0}, "greater than 0"),
        ({"price": -1.5}, "greater than 0"),
        ({"price": 1e12}, "less than"),
        ({"currency": "dollars"}, "3-letter code"),
        ({"currency": "U5D"}, "3-letter code"),
    ],
)
def test_add_lot_rejects_invalid_input_with_422(client, empty_stores, change, fragment):
    pid = _create(client)["portfolioId"]
    payload = {k: v for k, v in {**_GOOD_LOT, **change}.items() if v is not None}

    resp = client.post(f"/portfolio/{pid}/lots", json=payload)

    assert resp.status_code == 422, resp.text
    assert fragment in resp.text
    assert empty_stores.portfolios.lot_count() == 0


# ==========================================================================
# GET /portfolio/{id} and GET /portfolio?userId=
# ==========================================================================
def test_get_shows_cash_summary_and_lots(client):
    pid, earlier, later, sap = _design_example(client)

    resp = client.get(f"/portfolio/{pid}")

    assert resp.status_code == 200
    assert resp.json() == {
        "portfolioId": pid,
        "userId": "u1",
        "cash": {"EUR": 250.0, "USD": 1500.0},
        "summary": {
            "EUR": {
                "costBasis": 1524.0,
                "positions": [
                    {"symbol": "SAP.DE", "quantity": 8, "averageCost": 190.5, "costBasis": 1524.0, "lotCount": 1}
                ],
            },
            "USD": {
                "costBasis": 2750.0,
                "positions": [
                    {"symbol": "AAPL", "quantity": 15, "averageCost": 183.333333, "costBasis": 2750.0, "lotCount": 2}
                ],
            },
        },
        "lotCount": 3,
        "lots": [  # by trade date, not by when they were recorded
            {"lotId": earlier["lotId"], "symbol": "AAPL", "tradeDate": "2024-03-01", "quantity": 10,
             "price": 175.0, "currency": "USD"},
            {"lotId": later["lotId"], "symbol": "AAPL", "tradeDate": "2025-01-15", "quantity": 5,
             "price": 200.0, "currency": "USD"},
            {"lotId": sap["lotId"], "symbol": "SAP.DE", "tradeDate": "2025-06-02", "quantity": 8,
             "price": 190.5, "currency": "EUR"},
        ],
    }
    assert list(resp.json()) == ["portfolioId", "userId", "cash", "summary", "lotCount", "lots"]


def test_get_a_new_portfolio_has_an_empty_summary_and_no_lots(client):
    pid = _create(client, cash={"USD": 100})["portfolioId"]

    body = client.get(f"/portfolio/{pid}").json()

    assert body["summary"] == {} and body["lots"] == [] and body["lotCount"] == 0
    assert body["cash"] == {"USD": 100.0}  # a cash-only currency is not a position


def test_lots_on_the_same_date_keep_the_order_they_were_recorded(client):
    pid = _create(client)["portfolioId"]
    ids = [_lot(client, pid, symbol, "2025-03-03")["lotId"] for symbol in ("MSFT", "AAPL", "VTI")]
    ids.insert(0, _lot(client, pid, "ZZZ", "2025-03-02")["lotId"])

    lots = client.get(f"/portfolio/{pid}").json()["lots"]

    assert [lot["lotId"] for lot in lots] == ids


def test_get_by_user_returns_the_same_body_as_get_by_id(client):
    pid, *_ = _design_example(client)

    by_id = client.get(f"/portfolio/{pid}")
    by_user = client.get("/portfolio", params={"userId": "u1"})

    assert by_user.status_code == 200
    assert by_user.json() == by_id.json()
    assert by_user.json()["portfolioId"] == pid


def test_get_by_user_matches_case_insensitively_and_only_that_users_portfolio(client):
    client.post("/user", json={"userId": "Alice"})
    alice = _create(client, user="alice")["portfolioId"]
    _create(client, user="u1")

    for user in ("alice", "ALICE", "Alice"):
        body = client.get("/portfolio", params={"userId": user}).json()
        assert body["portfolioId"] == alice and body["userId"] == "Alice"


def test_get_by_user_is_404_for_an_unregistered_user_or_one_without_a_portfolio(client):
    resp = client.get("/portfolio", params={"userId": "ghost"})
    assert resp.status_code == 404 and resp.json()["detail"] == "User ghost not found."

    resp = client.get("/portfolio", params={"userId": "U1"})
    assert resp.status_code == 404 and resp.json()["detail"] == "User u1 has no portfolio."


def test_get_by_user_without_user_id_is_422(client):
    assert client.get("/portfolio").status_code == 422


def test_get_an_unknown_portfolio_is_404(client):
    resp = client.get("/portfolio/nope1234")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Portfolio nope1234 not found."


def test_portfolio_ids_are_case_sensitive(client):
    pid = _create(client)["portfolioId"]
    other = pid.swapcase()
    if other != pid:
        assert client.get(f"/portfolio/{other}").status_code == 404


# ==========================================================================
# The summary
# ==========================================================================
def _lots(*specs):
    """Lot records from (symbol, quantity, price, currency) tuples."""
    return [
        Lot(id=f"L{i}", portfolio_id="P", symbol=symbol, trade_date=date(2025, 1, 1),
            quantity=Decimal(str(quantity)), price=Decimal(str(price)), currency=currency)
        for i, (symbol, quantity, price, currency) in enumerate(specs)
    ]


def test_summary_groups_by_currency_then_symbol_alphabetically():
    summary = summarize(_lots(
        ("VTI", 1, 250, "USD"), ("SAP.DE", 2, 190, "EUR"), ("AAPL", 1, 200, "USD"), ("BARC.L", 100, 2.1, "GBP"),
    ))

    assert list(summary) == ["EUR", "GBP", "USD"]
    assert [p["symbol"] for p in summary["USD"]["positions"]] == ["AAPL", "VTI"]
    assert summary["USD"]["costBasis"] == 450.0
    assert summary["GBP"]["costBasis"] == 210.0


def test_summary_combines_lots_of_a_symbol_with_a_weighted_average_cost():
    summary = summarize(_lots(("AAPL", 10, 175, "USD"), ("AAPL", 5, 200, "USD"), ("AAPL", 1, 250, "USD")))

    assert summary["USD"]["positions"] == [
        {"symbol": "AAPL", "quantity": 16, "averageCost": 187.5, "costBasis": 3000.0, "lotCount": 3}
    ]


def test_summary_is_exact_decimal_arithmetic():
    # with binary floats, 3 x (0.1 x 0.1) is 0.030000000000000006
    summary = summarize(_lots(("X", "0.1", "0.1", "USD"), ("X", "0.1", "0.1", "USD"), ("X", "0.1", "0.1", "USD")))

    position = summary["USD"]["positions"][0]
    assert position["quantity"] == 0.3 and isinstance(position["quantity"], float)
    assert position["costBasis"] == 0.03
    assert position["averageCost"] == 0.1


def test_summary_rounds_average_cost_half_even_to_6_places():
    # average 1.0000005 -> the even neighbour 1.000000; 1.0000015 -> 1.000002
    half_to_even_down = summarize(_lots(("A", 1, "1.000001", "USD"), ("A", 1, "1.000000", "USD")))
    half_to_even_up = summarize(_lots(("A", 1, "1.000003", "USD"), ("A", 1, "1.000000", "USD")))

    assert half_to_even_down["USD"]["positions"][0]["averageCost"] == 1.0
    assert half_to_even_up["USD"]["positions"][0]["averageCost"] == 1.000002
    # only averageCost is rounded: the cost basis keeps every digit
    assert half_to_even_down["USD"]["positions"][0]["costBasis"] == 2.000001


def test_summary_repeating_average_cost_is_rounded():
    summary = summarize(_lots(("A", 3, "1", "USD"), ("A", 3, "1", "USD"), ("A", 3, "2", "USD")))
    position = summary["USD"]["positions"][0]
    assert position["costBasis"] == 12.0 and position["quantity"] == 9
    assert position["averageCost"] == 1.333333


def test_summary_keeps_a_symbol_bought_in_two_currencies_apart():
    summary = summarize(_lots(("AAPL", 1, 200, "USD"), ("AAPL", 2, 180, "EUR")))

    assert summary["USD"]["positions"][0]["costBasis"] == 200.0
    assert summary["EUR"]["positions"][0] == {
        "symbol": "AAPL", "quantity": 2, "averageCost": 180.0, "costBasis": 360.0, "lotCount": 1,
    }


def test_summary_of_no_lots_is_empty():
    assert summarize([]) == {}


def test_summary_handles_the_largest_accepted_values_exactly():
    big = "999999999999.99999999"  # just under MAX_AMOUNT, 8 decimal places
    summary = summarize(_lots(("A", big, big, "USD"), ("A", "0.00000001", "0.00000001", "USD")))

    position = summary["USD"]["positions"][0]
    assert position["lotCount"] == 2
    assert position["costBasis"] == float(Decimal(big) * Decimal(big) + Decimal("1e-16"))


# ==========================================================================
# DELETE /portfolio/{id}
# ==========================================================================
def test_delete_removes_the_portfolio_its_cash_and_its_lots(client, empty_stores):
    pid, *_ = _design_example(client)

    resp = client.delete(f"/portfolio/{pid}")

    assert resp.status_code == 200
    assert resp.json() == {"portfolioId": pid, "deleted": True}
    assert client.get(f"/portfolio/{pid}").status_code == 404
    assert client.get("/portfolio", params={"userId": "u1"}).status_code == 404
    assert len(empty_stores.portfolios) == 0
    assert empty_stores.portfolios.lot_count() == 0  # cascaded


def test_delete_twice_or_an_unknown_portfolio_is_404(client):
    pid = _create(client)["portfolioId"]
    client.delete(f"/portfolio/{pid}")

    resp = client.delete(f"/portfolio/{pid}")

    assert resp.status_code == 404
    assert resp.json()["detail"] == f"Portfolio {pid} not found."


def test_after_delete_the_user_can_create_a_fresh_portfolio(client):
    old = _design_example(client)[0]
    client.delete(f"/portfolio/{old}")

    new = _create(client, cash={"GBP": 10})

    assert new["portfolioId"] != old
    body = client.get("/portfolio", params={"userId": "u1"}).json()
    assert body["cash"] == {"GBP": 10.0} and body["lots"] == [] and body["summary"] == {}


def test_delete_leaves_other_users_portfolios_alone(client):
    mine = _create(client, user="u1")["portfolioId"]
    theirs = _create(client, user="u2", cash={"USD": 7})["portfolioId"]
    _lot(client, theirs)

    client.delete(f"/portfolio/{mine}")

    body = client.get(f"/portfolio/{theirs}").json()
    assert body["cash"] == {"USD": 7.0} and body["lotCount"] == 1


def test_lots_cannot_be_added_to_a_deleted_portfolio(client):
    pid = _create(client)["portfolioId"]
    client.delete(f"/portfolio/{pid}")

    resp = client.post(f"/portfolio/{pid}/lots", json=_GOOD_LOT)

    assert resp.status_code == 404


# ==========================================================================
# End to end: one portfolio's whole life, numbers checked at every step
# ==========================================================================
def _position(symbol, quantity, average_cost, cost_basis, lot_count):
    return {"symbol": symbol, "quantity": quantity, "averageCost": average_cost, "costBasis": cost_basis,
            "lotCount": lot_count}


def _fetch_and_check(client, pid, user, cash, summary, lots):
    """GET the portfolio by id and by user; both must be exactly the
    expected state. `lots` are (lotId, symbol, tradeDate, quantity, price,
    currency) in the expected order."""
    by_id = client.get(f"/portfolio/{pid}")
    by_user = client.get("/portfolio", params={"userId": user})
    assert by_id.status_code == by_user.status_code == 200
    expected = {
        "portfolioId": pid,
        "userId": user,
        "cash": cash,
        "summary": summary,
        "lotCount": len(lots),
        "lots": [
            {"lotId": lot_id, "symbol": symbol, "tradeDate": trade_date, "quantity": quantity, "price": price,
             "currency": currency}
            for lot_id, symbol, trade_date, quantity, price, currency in lots
        ],
    }
    assert by_id.json() == expected
    assert by_user.json() == expected
    # `==` ignores key order; currencies must also come back alphabetically
    body = by_id.json()
    assert list(body["cash"]) == sorted(cash) and list(body["summary"]) == sorted(summary)
    return expected


def test_portfolio_lifecycle_lots_in_several_currencies_then_delete(client, no_upstream):
    budget_before = no_upstream

    # -- two users; u2's portfolio is the bystander that must never change --
    u1_cash = {"EUR": 250.0, "GBP": 100.0, "USD": 1500.0}
    pid = _create(client, user="u1", cash={"USD": 1500.00, "EUR": 250, "gbp": "100"})["portfolioId"]
    other = _create(client, user="u2", cash={"USD": 10000, "JPY": 50000})["portfolioId"]
    toyota = _lot(client, other, "7203.T", "2025-04-01", 100, 2500, "JPY")["lotId"]
    msft_u2 = _lot(client, other, "MSFT", "2025-04-02", 3, 410.5, "USD")["lotId"]
    bystander = _fetch_and_check(
        client, other, "u2",
        cash={"JPY": 50000.0, "USD": 10000.0},
        summary={
            "JPY": {"costBasis": 250000.0, "positions": [_position("7203.T", 100, 2500.0, 250000.0, 1)]},
            "USD": {"costBasis": 1231.5, "positions": [_position("MSFT", 3, 410.5, 1231.5, 1)]},
        },
        lots=[(toyota, "7203.T", "2025-04-01", 100, 2500.0, "JPY"), (msft_u2, "MSFT", "2025-04-02", 3, 410.5, "USD")],
    )

    # -- step 0: a fresh portfolio - cash only, no positions ----------------
    _fetch_and_check(client, pid, "u1", u1_cash, summary={}, lots=[])

    # -- step 1: first USD lot ------------------------------------------------
    aapl_1 = _lot(client, pid, "AAPL", "2024-03-01", 10, 175, "USD")["lotId"]
    _fetch_and_check(
        client, pid, "u1", u1_cash,
        summary={"USD": {"costBasis": 1750.0, "positions": [_position("AAPL", 10, 175.0, 1750.0, 1)]}},
        lots=[(aapl_1, "AAPL", "2024-03-01", 10, 175.0, "USD")],
    )

    # -- step 2: a EUR lot - a new currency group; USD is unchanged ----------
    sap = _lot(client, pid, "sap.de", "2025-06-02", 8, 190.50, "eur")["lotId"]
    _fetch_and_check(
        client, pid, "u1", u1_cash,
        summary={
            "EUR": {"costBasis": 1524.0, "positions": [_position("SAP.DE", 8, 190.5, 1524.0, 1)]},
            "USD": {"costBasis": 1750.0, "positions": [_position("AAPL", 10, 175.0, 1750.0, 1)]},
        },
        lots=[(aapl_1, "AAPL", "2024-03-01", 10, 175.0, "USD"), (sap, "SAP.DE", "2025-06-02", 8, 190.5, "EUR")],
    )

    # -- step 3: AAPL again at a different price, dated before the EUR lot ---
    #    15 shares, 1750 + 1000 = 2750, average 183.333333 (rounded)
    aapl_2 = _lot(client, pid, "AAPL", "2025-01-15", 5, 200.00, "USD")["lotId"]
    _fetch_and_check(
        client, pid, "u1", u1_cash,
        summary={
            "EUR": {"costBasis": 1524.0, "positions": [_position("SAP.DE", 8, 190.5, 1524.0, 1)]},
            "USD": {"costBasis": 2750.0, "positions": [_position("AAPL", 15, 183.333333, 2750.0, 2)]},
        },
        lots=[
            (aapl_1, "AAPL", "2024-03-01", 10, 175.0, "USD"),
            (aapl_2, "AAPL", "2025-01-15", 5, 200.0, "USD"),
            (sap, "SAP.DE", "2025-06-02", 8, 190.5, "EUR"),
        ],
    )

    # -- step 4: a GBP lot with fractional shares: 120.5 x 2.345 = 282.5725 ---
    barc = _lot(client, pid, "BARC.L", "2025-02-10", "120.5", "2.345", "GBP")["lotId"]
    # -- step 5: a second USD symbol, recorded after AAPL but sorting before it:
    #    2.5 x 12.10 = 30.25; USD total 2750 + 30.25 = 2780.25
    aal = _lot(client, pid, "AAL", "2025-03-03", 2.5, 12.10, "USD")["lotId"]
    _fetch_and_check(
        client, pid, "u1", u1_cash,  # purchases never move the cash balances
        summary={
            "EUR": {"costBasis": 1524.0, "positions": [_position("SAP.DE", 8, 190.5, 1524.0, 1)]},
            "GBP": {"costBasis": 282.5725, "positions": [_position("BARC.L", 120.5, 2.345, 282.5725, 1)]},
            "USD": {
                "costBasis": 2780.25,
                "positions": [  # alphabetical, not in the order recorded
                    _position("AAL", 2.5, 12.1, 30.25, 1),
                    _position("AAPL", 15, 183.333333, 2750.0, 2),
                ],
            },
        },
        lots=[
            (aapl_1, "AAPL", "2024-03-01", 10, 175.0, "USD"),
            (aapl_2, "AAPL", "2025-01-15", 5, 200.0, "USD"),
            (barc, "BARC.L", "2025-02-10", 120.5, 2.345, "GBP"),
            (aal, "AAL", "2025-03-03", 2.5, 12.1, "USD"),
            (sap, "SAP.DE", "2025-06-02", 8, 190.5, "EUR"),
        ],
    )
    state = client.get("/status").json()["state"]
    assert (state["portfolios"], state["portfolio_lots"]) == (2, 5 + 2)

    # -- step 6: delete u1's portfolio: its cash, lots and summary are gone ---
    assert client.delete(f"/portfolio/{pid}").json() == {"portfolioId": pid, "deleted": True}

    assert client.get(f"/portfolio/{pid}").status_code == 404
    assert client.get("/portfolio", params={"userId": "u1"}).json() == {"detail": "User u1 has no portfolio."}
    state = client.get("/status").json()["state"]
    assert (state["portfolios"], state["portfolio_lots"]) == (1, 2)  # only u2's remain
    assert client.get(f"/portfolio/{other}").json() == bystander  # u2: same cash, summary, lots
    assert client.get("/portfolio", params={"userId": "u2"}).json() == bystander

    # -- step 7: u1 starts over - only the new balances, nothing carried over -
    fresh = _create(client, user="u1", cash={"CHF": 42.5})["portfolioId"]
    assert fresh != pid
    _fetch_and_check(client, fresh, "u1", {"CHF": 42.5}, summary={}, lots=[])

    assert stock_router._limiter.remaining() == budget_before  # Yahoo never asked


# ==========================================================================
# Across the API
# ==========================================================================
def test_no_portfolio_route_calls_yahoo_or_spends_budget(client, no_upstream):
    budget_before = no_upstream
    pid = _create(client, cash={"USD": 1})["portfolioId"]
    _lot(client, pid, "AAPL")
    _lot(client, pid, "SAP.DE", currency="EUR")
    assert client.get(f"/portfolio/{pid}").status_code == 200
    assert client.get("/portfolio", params={"userId": "u1"}).status_code == 200
    assert client.delete(f"/portfolio/{pid}").status_code == 200

    assert stock_router._limiter.remaining() == budget_before


def test_status_counts_portfolios_and_lots(client):
    pid, *_ = _design_example(client)
    _create(client, user="u2")

    state = client.get("/status").json()["state"]

    assert state["portfolios"] == 2 and state["portfolio_lots"] == 3


def test_delete_cache_does_not_touch_portfolios(client):
    pid, *_ = _design_example(client)
    before = client.get(f"/portfolio/{pid}").json()

    assert client.delete("/cache").status_code == 200

    assert client.get(f"/portfolio/{pid}").json() == before


def test_openapi_lists_the_portfolio_routes():
    from main import app

    paths = app.openapi()["paths"]
    assert set(paths["/portfolio"]) == {"post", "get"}
    assert set(paths["/portfolio/{portfolio_id}"]) == {"get", "delete"}
    assert set(paths["/portfolio/{portfolio_id}/lots"]) == {"post"}
    params = {p["name"]: p for p in paths["/portfolio"]["get"]["parameters"]}
    assert params["userId"]["in"] == "query" and params["userId"]["required"] is True


# ==========================================================================
# The store on its own
# ==========================================================================
def test_store_roundtrip_one_per_user_and_records_are_read_only():
    store = SqlitePortfolioStore(StateDatabase(":memory:"))

    created = store.create(" Alice ", {"usd": Decimal("10.50")})
    assert created.user_id == "Alice" and dict(created.cash) == {"USD": Decimal("10.50")}
    assert store.get_for_user("alice") == store.get(created.id) == created
    with pytest.raises(DuplicatePortfolio):
        store.create("ALICE", {})
    with pytest.raises(PortfolioNotFound, match="User bob has no portfolio"):
        store.get_for_user("bob")
    with pytest.raises(PortfolioNotFound, match="Portfolio nope not found"):
        store.get("nope")

    lot = store.add_lot(created.id, " aapl ", date(2025, 1, 15), Decimal("5"), Decimal("200.00"), "usd")
    assert (lot.symbol, lot.currency, lot.price) == ("AAPL", "USD", Decimal("200.00"))
    assert store.get(created.id).lots == (lot,)

    with pytest.raises(TypeError):
        store.get(created.id).cash["USD"] = Decimal(0)  # read-only mapping
    with pytest.raises(AttributeError):
        lot.price = Decimal(1)  # frozen record


@pytest.mark.parametrize(
    "kwargs",
    [
        {"symbol": "  "},
        {"trade_date": "2025-01-15"},
        {"trade_date": datetime(2025, 1, 15, tzinfo=timezone.utc)},
        {"quantity": Decimal(0)},
        {"quantity": 5},  # not a Decimal
        {"price": Decimal("-1")},
        {"price": Decimal("NaN")},
        {"currency": "EURO"},
    ],
)
def test_store_refuses_invalid_lots(kwargs):
    store = SqlitePortfolioStore(StateDatabase(":memory:"))
    pid = store.create("u1", {}).id
    args = dict(symbol="AAPL", trade_date=date(2025, 1, 15), quantity=Decimal(1), price=Decimal(1), currency="USD")

    with pytest.raises(ValueError):
        store.add_lot(pid, **{**args, **kwargs})
    assert store.lot_count() == 0


def test_store_refuses_invalid_portfolios():
    store = SqlitePortfolioStore(StateDatabase(":memory:"))
    with pytest.raises(ValueError):
        store.create("  ", {})
    with pytest.raises(ValueError):
        store.create("u1", {"USD": Decimal("-1")})
    with pytest.raises(ValueError):
        store.create("u1", {"usd": Decimal(1), "USD": Decimal(2)})
    assert len(store) == 0


def test_store_add_lot_to_unknown_portfolio_raises():
    store = SqlitePortfolioStore(StateDatabase(":memory:"))
    with pytest.raises(PortfolioNotFound):
        store.add_lot("nope", "AAPL", date(2025, 1, 15), Decimal(1), Decimal(1), "USD")


def test_the_database_cascades_lot_deletion():
    db = StateDatabase(":memory:")
    store = SqlitePortfolioStore(db)
    keep = store.create("u1", {}).id
    drop = store.create("u2", {}).id
    store.add_lot(keep, "AAPL", date(2025, 1, 15), Decimal(1), Decimal(1), "USD")
    store.add_lot(drop, "AAPL", date(2025, 1, 15), Decimal(1), Decimal(1), "USD")

    db.conn.execute("DELETE FROM portfolios WHERE id = ?", (drop,))  # plain SQL: the FK does the work

    assert store.lot_count() == 1 and store.get(keep).lots[0].portfolio_id == keep


def test_store_persists_across_reopen_exactly(tmp_path):
    path = str(tmp_path / "state.sqlite")
    first = StateDatabase(path)
    store = SqlitePortfolioStore(first)
    created = store.create("u1", {"USD": Decimal("0.1"), "EUR": Decimal("250")})
    later = store.add_lot(created.id, "AAPL", date(2025, 1, 15), Decimal("0.1"), Decimal("200.12345678"), "USD")
    earlier = store.add_lot(created.id, "SAP.DE", date(2024, 3, 1), Decimal("8"), Decimal("190.5"), "EUR")
    first.close()

    reopened = SqlitePortfolioStore(StateDatabase(path))
    loaded = reopened.get_for_user("U1")
    assert loaded == reopened.get(created.id)
    assert dict(loaded.cash) == {"EUR": Decimal("250"), "USD": Decimal("0.1")}
    assert loaded.lots == (earlier, later)
    assert loaded.lots[1].price == Decimal("200.12345678") and loaded.lots[1].quantity == Decimal("0.1")
    assert loaded.created_at == created.created_at
    with pytest.raises(DuplicatePortfolio):
        reopened.create("u1", {})


def test_an_existing_state_database_gains_the_portfolio_tables_without_a_version_bump(tmp_path):
    """A file written before portfolios existed (users + watchlists only)
    opens unchanged: the new tables are added, nothing else moves."""
    path = str(tmp_path / "state.sqlite")
    old = StateDatabase(path)
    SqliteUserStore(old).create("alice")
    watchlist = SqliteWatchlistStore(old).create("alice", "Tech", ["AAPL"])
    old.close()

    db = StateDatabase(path)
    users, watchlists, portfolios = SqliteUserStore(db), SqliteWatchlistStore(db), SqlitePortfolioStore(db)

    assert db.conn.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,) == (1,)
    assert users.get("alice").id == "alice" and watchlists.get(watchlist.id) == watchlist
    assert len(portfolios) == 0
    assert portfolios.create("alice", {"USD": Decimal(1)}).user_id == "alice"


def test_store_singleton_shares_the_state_database():
    assert stores.portfolios._db is stores.db
