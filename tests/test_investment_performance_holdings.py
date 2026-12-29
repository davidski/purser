"""A holding's figures at constant prices (issue #1344, second review of D2).

Random hand-tracked trades over two accounts and two securities, every
close constant: cash-funded buys and sells at the close, with and without
fees, and shares that come in or leave without the account's cash (a typed
cost far from the close included). Each holding then gains exactly minus the
fees its trades paid, its row and its own read agree to the cent, and the
holdings plus "Cash and other" add up to the scope, at every scope.
Synthetic data; money as Decimal.
"""

from decimal import Decimal
from itertools import product
from typing import Any

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy.orm import Session

from purser.core import performance as perf
from purser.investments import performance as figures_of
from purser.ledger import LedgerError
from tests.test_performance_flows import _account, _ago, _close, _event, _position, _transfer

D = Decimal
SYMBOLS = ("QHA", "QHB")
OPS = st.lists(
    st.tuples(
        st.sampled_from(["buy_cash", "sell_cash", "shares_in", "shares_out"]),
        st.integers(min_value=1, max_value=60),  # days ago
        st.integers(min_value=0, max_value=1),  # which account
        st.integers(min_value=0, max_value=1),  # which security
        st.integers(min_value=1, max_value=20),  # how many shares
        st.integers(min_value=0, max_value=3),  # fees in dollars
    ),
    min_size=3,
    max_size=20,
)


@settings(
    max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(ops=OPS)
# A sell-out day mixing a cash sale with a fee and shares leaving with no
# cash (review of the #1344 fix).
@example(
    ops=[("buy_cash", 10, 0, 1, 2, 0), ("sell_cash", 1, 0, 1, 1, 2), ("shares_out", 1, 0, 1, 1, 0)]
)
# Bought and sold out on one day, before the holding is first held overnight
# and after it was sold out (#1762).
@example(
    ops=[("buy_cash", 2, 0, 1, 1, 0), ("sell_cash", 2, 0, 1, 1, 1), ("buy_cash", 1, 0, 1, 1, 0)]
)
@example(
    ops=[
        ("buy_cash", 4, 0, 1, 1, 0),
        ("sell_cash", 3, 0, 1, 1, 0),
        ("buy_cash", 1, 0, 1, 1, 0),
        ("sell_cash", 1, 0, 1, 1, 1),
    ]
)
def test_at_constant_prices_a_holding_gains_minus_its_fees(
    clean_db: None, db_session: Session, ops: list[tuple[str, int, int, int, int, int]]
) -> None:
    session = db_session
    from tests.conftest import reset_db

    session.rollback()
    reset_db(session.get_bind())
    checking = _account(session, "Checking", "checking")
    from tests.test_performance_flows import _flat

    _flat(session, checking, "income.salary", "100000", _ago(120))
    for symbol in SYMBOLS:
        _close(session, symbol, "10", _ago(110))
    accounts = [_account(session, "A"), _account(session, "B")]
    positions = {}
    for k, account in enumerate(accounts):
        _transfer(session, checking, account, "20000", _ago(100))
        for s, symbol in enumerate(SYMBOLS):
            # One holding starts with shares, the others from nothing.
            start = "50" if (k, s) == (0, 0) else "0"
            positions[(k, s)] = _position(session, account, symbol, start, _ago(90))
    fees: dict[tuple[int, str], Decimal] = {}
    for kind, days_ago, which, sec, n, fee in ops:
        position = positions[(which, sec)]
        on = _ago(days_ago)
        paid = D(fee) if fee else None
        try:
            with session.begin_nested():
                if kind == "buy_cash":
                    _event(
                        session,
                        position,
                        "buy",
                        str(n),
                        on,
                        price=D(10),
                        fees=paid,
                        funded_from="cash",
                    )
                elif kind == "sell_cash":
                    _event(
                        session,
                        position,
                        "sell",
                        str(n),
                        on,
                        price=D(10),
                        fees=paid,
                        proceeds_to="cash",
                    )
                elif kind == "shares_in":
                    # A typed cost far from the close: counted at the close.
                    _event(session, position, "buy", str(n), on, price=D(2), funded_from="none")
                else:
                    _event(session, position, "transfer_out", str(n), on)
        except LedgerError:
            continue  # more shares than held, or the like: never recorded
        if kind in ("buy_cash", "sell_cash") and paid is not None:
            key = (which, SYMBOLS[sec])
            fees[key] = fees.get(key, D(0)) + paid
    session.commit()

    def check(account_ids: list[int]) -> None:
        scope = {"account_id": accounts[account_ids[0]].id} if len(account_ids) == 1 else {}
        result = figures_of.compute(
            session, period="1y", benchmarks=[], breakdown="holding", **scope
        )
        assert result.figures is not None
        rows = {r.key: r for r in result.rows}
        assert sum((r.gain for r in result.rows), D(0)) == result.figures.gain
        # At constant prices the accounts lose exactly the fees.
        paid = sum((f for (k, _s), f in fees.items() if k in account_ids), D(0))
        assert result.figures.gain == -paid, (result.figures.gain, paid)
        for symbol in SYMBOLS:
            expected = -sum((fees.get((k, symbol), D(0)) for k in account_ids), D(0))
            row = rows.get(symbol)
            if row is None:
                assert expected == 0
                continue
            assert row.gain == expected, (symbol, row.gain, expected)
            own = figures_of.compute(session, period="1y", benchmarks=[], symbol=symbol, **scope)
            assert own.holding is not None
            assert own.holding.gain_on_it == row.gain

    check([0])
    check([1])
    check([0, 1])


@pytest.mark.parametrize("bought", [58, 1])
def test_a_holding_sold_out_yesterday_gains_minus_its_fee(
    clean_db: None, db_session: Session, bought: int
) -> None:
    """Hypothesis' failing example (#1344): one share bought with cash and
    sold out yesterday at the close with a $2 fee, bought long before or the
    same day. Its row, its own read and its line all lose the fee."""
    session = db_session
    checking = _account(session, "Checking", "checking")
    from tests.test_performance_flows import _flat

    _flat(session, checking, "income.salary", "100000", _ago(120))
    _close(session, "QHB", "10", _ago(110))
    account = _account(session, "A")
    _transfer(session, checking, account, "20000", _ago(100))
    position = _position(session, account, "QHB", "0", _ago(90))
    _event(session, position, "buy", "1", _ago(bought), price=D(10), funded_from="cash")
    _event(session, position, "sell", "1", _ago(1), price=D(10), fees=D(2), proceeds_to="cash")
    session.commit()
    result = figures_of.compute(
        session, period="1y", benchmarks=[], breakdown="holding", account_id=account.id
    )
    rows = {r.key: r for r in result.rows}
    assert "QHB" in rows
    assert rows["QHB"].gain == D(-2)
    own = figures_of.compute(
        session, period="1y", benchmarks=[], symbol="QHB", account_id=account.id
    )
    assert own.holding is not None and own.holding.gain_on_it == D(-2)
    # The Holdings tab's Performance columns read the same pass.
    line = figures_of.HoldingPerformance(session, [account], period="1y").line(account.id, "QHB")
    assert line is not None and line.gain == D(-2)


@pytest.mark.parametrize("leaves", ["transfer_out", "sell_none"])
def test_a_sell_out_day_with_a_cash_sale_and_shares_leaving(
    clean_db: None, db_session: Session, leaves: str
) -> None:
    """Review of the #1344 fix: two shares bought with cash; on one day one
    is sold with cash and a $2 fee and the other leaves with no cash. The
    holding and the account lose the fee; the share that left is money
    out at the day's close."""
    session = db_session
    checking = _account(session, "Checking", "checking")
    from tests.test_performance_flows import _flat

    _flat(session, checking, "income.salary", "100000", _ago(120))
    _close(session, "QHB", "10", _ago(110))
    account = _account(session, "A")
    _transfer(session, checking, account, "20000", _ago(100))
    position = _position(session, account, "QHB", "0", _ago(90))
    _event(session, position, "buy", "2", _ago(10), price=D(10), funded_from="cash")
    _event(session, position, "sell", "1", _ago(1), price=D(10), fees=D(2), proceeds_to="cash")
    if leaves == "transfer_out":
        _event(session, position, "transfer_out", "1", _ago(1))
    else:
        _event(session, position, "sell", "1", _ago(1), price=D(10), proceeds_to="none")
    session.commit()
    result = figures_of.compute(
        session, period="1y", benchmarks=[], breakdown="holding", account_id=account.id
    )
    assert result.figures is not None
    assert (result.figures.gain, result.figures.added) == (D(-2), D(-10))
    rows = {r.key: r for r in result.rows}
    assert rows["QHB"].gain == D(-2)
    own = figures_of.compute(
        session, period="1y", benchmarks=[], symbol="QHB", account_id=account.id
    )
    assert own.holding is not None and own.holding.gain_on_it == D(-2)


@pytest.mark.parametrize("priced_by", ["feed", "split"])
def test_shares_leaving_on_a_sell_out_day_count_at_the_projections_close(
    clean_db: None, db_session: Session, priced_by: str
) -> None:
    """Second review of the #1344 fix: shares leaving with no cash on a
    sell-out day count at the close the projection uses on a day some
    remain: a feed-implied close (no close stored, the ticker priced by a
    bank-connected account's rows), and a close from before a split, in the
    post-split shares."""
    from purser.holdings import service
    from purser.models import HoldingsSnapshot
    from tests.test_performance_flows import _flat

    session = db_session
    checking = _account(session, "Checking", "checking")
    _flat(session, checking, "income.salary", "100000", _ago(120))
    if priced_by == "feed":
        plan = _account(session, "Plan", manual=False)
        for n in (120, 60, 1):
            session.add(
                HoldingsSnapshot(
                    account_id=plan.id,
                    as_of=_ago(n),
                    symbol="QSO",
                    quantity=D(10),
                    market_value=D(100),
                    source="feed",
                )
            )
    else:
        _close(session, "QSO", "20", _ago(110))
    account = _account(session, "A")
    _transfer(session, checking, account, "20000", _ago(100))
    position = _position(session, account, "QSO", "0", _ago(90))
    if priced_by == "feed":
        _event(session, position, "buy", "2", _ago(10), price=D(10), funded_from="cash")
    else:
        _event(session, position, "buy", "1", _ago(10), price=D(20), funded_from="cash")
        service.record_split(
            session,
            position_id=position,
            occurred_on=_ago(5),
            numerator=2,
            denominator=1,
            token=None,
        )
    # Two shares at 10 now; one sold with cash and a $2 fee, one leaves.
    _event(session, position, "sell", "1", _ago(1), price=D(10), fees=D(2), proceeds_to="cash")
    _event(session, position, "transfer_out", "1", _ago(1))
    session.commit()
    result = figures_of.compute(
        session, period="1y", benchmarks=[], breakdown="holding", account_id=account.id
    )
    assert result.figures is not None
    assert (result.figures.gain, result.figures.added) == (D(-2), D(-10))
    rows = {r.key: r for r in result.rows}
    assert rows["QSO"].gain == D(-2)


def _agrees(own: figures_of.Result, row: figures_of.Row) -> None:
    """A holding's own page states the dollars of its row (#1762), in its
    tile and in its figures and steps alike."""
    assert own.holding is not None and own.figures is not None
    fig, paid = own.figures, own.holding.paid_out or D(0)
    assert own.holding.gain_on_it == row.gain
    assert own.holding.money_added == row.money_added + row.joined
    assert own.holding.paid_out == row.paid_out
    assert fig.end_value == row.end_value
    assert fig.gain + paid == row.gain
    # A holding bought in the period opens on what its first day put in, so
    # there the start and the money added are compared together.
    if row.start_value:
        assert fig.start_value == row.start_value
        assert fig.flows == row.money_added + row.joined
    assert fig.start_value + fig.flows == row.start_value + row.money_added + row.joined
    assert fig.market_gain + paid == row.gain
    assert fig.end_value - fig.start_value - fig.flows == fig.gain
    assert fig.market_gain == fig.gain - fig.income - fig.fees
    amounts = {s.kind: s.amount for s in own.steps}
    assert amounts.pop("end") == sum(amounts.values())
    assert amounts["start"] == fig.start_value and amounts["added"] == fig.flows
    assert amounts["market"] == fig.market_gain  # whole cents in, whole cents out


def _keeps_what_agreed(own: figures_of.Result, row: figures_of.Row) -> None:
    """The period's dollars change a page only where its own days disagree
    with the row: a page they already explain keeps every figure."""
    assert own.daily is not None and own.figures is not None
    days = perf.figures(own.daily)
    put = row.start_value + row.money_added + row.joined
    if (days.end_value, days.start_value + days.flows) == (row.end_value, put):
        assert own.figures == days


TRADES = st.lists(
    st.tuples(
        st.integers(min_value=0, max_value=4),  # days ago: few, so days collide
        st.integers(min_value=0, max_value=1),  # which account
        st.booleans(),  # bought and sold out the same day, or one trade
        st.sampled_from([1, 2, -1, -2]),  # shares bought (+) or sold (-)
        st.sampled_from(["9", "10", "12.5"]),  # the buy's price, or the trade's
        st.sampled_from(["8", "10", "15"]),  # the same day's sale
        st.integers(min_value=0, max_value=1),  # fees in dollars
    ),
    min_size=1,
    max_size=6,
)


@settings(
    max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    trades=TRADES,
    closes=st.lists(st.sampled_from(["9", "10", "11"]), min_size=5, max_size=5),
    held=st.tuples(st.sampled_from([0, 3]), st.sampled_from([0, 3])),
)
# Held when the period opens, more bought in it at a higher close, and
# another account joining in it with shares of its own.
@example(trades=[(1, 0, False, 1, "12.5", "10", 0)], closes=["11"] * 5, held=(3, 3))
# The issue's smallest case: 10.00 in, 9.00 out, and one share kept.
@example(
    trades=[(2, 0, True, 1, "10", "10", 1), (1, 0, False, 1, "10", "10", 0)],
    closes=["10"] * 5,
    held=(0, 0),
)
# Its larger one, the day trade in another account than the shares kept.
@example(
    trades=[(2, 1, True, 2, "10", "15", 0), (1, 0, False, 1, "10", "10", 0)],
    closes=["10"] * 5,
    held=(0, 0),
)
# Bought today, under the close.
@example(trades=[(0, 0, False, 1, "9", "10", 0)], closes=["10"] * 5, held=(0, 0))
def test_a_holdings_page_states_its_rows_dollars(
    clean_db: None,
    db_session: Session,
    trades: list[tuple[int, int, bool, int, str, str, int]],
    closes: list[str],
    held: tuple[int, int],
) -> None:
    """Any trades, a day's shares all bought and sold included, at prices off
    the close while the close moves, on shares held before the period or not:
    the page, the row and the line agree, whether the period opens before the
    shares arrive, after, or between the trades. The second account joins
    tracking later than the first, on the day its shares arrive."""
    from tests.conftest import reset_db
    from tests.test_performance_flows import _flat

    session = db_session
    session.rollback()
    reset_db(session.get_bind())
    checking = _account(session, "Checking", "checking")
    _flat(session, checking, "income.salary", "100000", _ago(30))
    _close(session, "QHD", "10", _ago(25))
    for n, close in enumerate(closes):
        _close(session, "QHD", close, _ago(n))
    accounts = [_account(session, "A"), _account(session, "B")]
    positions = []
    for account, shares, funded, arrived in zip(accounts, held, (20, 6), (15, 6), strict=True):
        _transfer(session, checking, account, "20000", _ago(funded))
        positions.append(_position(session, account, "QHD", str(shares), _ago(arrived)))

    def trade(which: int, shares: int, on: int, price: str, fee: int) -> None:
        cash = {"funded_from": "cash"} if shares > 0 else {"proceeds_to": "cash"}
        try:
            with session.begin_nested():
                _event(
                    session,
                    positions[which],
                    "buy" if shares > 0 else "sell",
                    str(abs(shares)),
                    _ago(on),
                    price=D(price),
                    fees=D(fee) if fee else None,
                    **cash,
                )
        except LedgerError:
            pass  # more shares than held: never recorded

    for on, which, day_trade, shares, price, sold_at, fee in sorted(trades, key=lambda t: -t[0]):
        trade(which, abs(shares) if day_trade else shares, on, price, 0 if day_trade else fee)
        if day_trade:
            trade(which, -abs(shares), on, sold_at, fee)
    session.commit()

    for account, start in product((accounts[0], accounts[1], None), (None, _ago(10), _ago(2))):
        scope: dict[str, Any] = {"period": "1y"} if start is None else {"start": start}
        if account is not None:
            scope["account_id"] = account.id
        result = figures_of.compute(session, benchmarks=[], breakdown="holding", **scope)
        row = next((r for r in result.rows if r.key == "QHD"), None)
        if row is None:
            continue
        own = figures_of.compute(session, benchmarks=[], symbol="QHD", **scope)
        _agrees(own, row)
        _keeps_what_agreed(own, row)
        if start is None:
            mine = [account] if account is not None else accounts
            lines = figures_of.HoldingPerformance(session, mine, period="1y")
            line = lines.across("QHD", [a.id for a in mine])
            assert line is not None and line.gain == row.gain
