"""Investment performance over REST (issue #1344, decision 346): the figures
of a scope and a period, the benchmark, the breakdowns, a holding and a lot.

Synthetic accounts, symbols and closes; every amount is a Decimal string.
Provider closes are inserted with their total-return factors (decision
345), so a benchmark and a security's own return are read as the daily
price job would leave them."""

import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import db, ledger
from purser.core import performance as perf
from purser.holdings import service
from purser.investments import series as inv
from purser.models import Account, HoldingsSnapshot, SecurityPrice
from tests.conftest import today
from tests.test_performance_flows import _account, _close, _event, _flat, _position, _transfer

D = Decimal
FAKE_KEY = "test-key-not-real-0123456789abcdef"


def _ago(n: int) -> date:
    return today() - timedelta(days=n)


@pytest.fixture
def session(admin_client: TestClient) -> Iterator[Session]:
    with db.get_sessionmaker()() as s:
        yield s


def _tiingo(admin_client: TestClient) -> None:
    resp = admin_client.put(
        "/config",
        json={
            "price_provider": "tiingo",
            "price_api_key": FAKE_KEY,
            "price_benchmarks": ["QBENCH"],
        },
    )
    assert resp.status_code == 200, resp.text


def _provider_closes(
    session: Session, symbol: str, first: int, *, daily: str = "1", close: str = "10"
) -> None:
    """A Tiingo close every day from ``first`` days ago to yesterday, each
    with the factor ``daily`` (the day's total return as the provider
    states it)."""
    for n in range(first, 0, -1):
        session.add(
            SecurityPrice(
                symbol=symbol,
                price_date=_ago(n),
                source="tiingo",
                close=D(close),
                total_return_factor=None if n == first else D(daily),
            )
        )


def _get(admin_client: TestClient, **params: object) -> dict:  # type: ignore[type-arg]
    resp = admin_client.get("/investments/performance", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _ledger(session: Session) -> tuple[uuid.UUID, uuid.UUID]:
    """Two hand-tracked accounts at constant closes: A since 400 days ago
    with transfers and a dividend, B since 20 days ago."""
    checking = _account(session, "Checking", "checking")
    _flat(session, checking, "income.salary", "50000", _ago(500))
    _close(session, "QHOLD", "10", _ago(500))
    a = _account(session, "A")
    _transfer(session, checking, a, "5000", _ago(400))
    position = _position(session, a, "QHOLD", "0", _ago(399))
    _event(session, position, "buy", "300", _ago(300), price=D(10), funded_from="cash")
    _transfer(session, checking, a, "1000", _ago(100))
    _flat(session, a, "income.dividends", "40", _ago(50))
    b = _account(session, "B")
    _transfer(session, checking, b, "2000", _ago(20))
    session.commit()
    return a.id, b.id


class TestFigures:
    def test_the_whole_scope_over_a_year(self, admin_client: TestClient, session: Session) -> None:
        _ledger(session)
        body = _get(admin_client, period="1y")
        assert body["scope"]["kind"] == "all" and len(body["scope"]["account_ids"]) == 2
        fig = body["figures"]
        assert D(fig["start_value"]) == D(5000)
        assert D(fig["end_value"]) == D(8040)
        # The transfer 100 days ago, and B's opening transfer (money added
        # on the day it joined, as a rollover is).
        assert D(fig["money_added"]) == D(3000)
        assert D(fig["joined"]) == 0
        assert D(fig["income"]) == D(40) and D(fig["market_gain"]) == 0
        steps = body["steps"]
        assert sum(D(s["amount"]) for s in steps[1:-1]) + D(steps[0]["amount"]) == D(
            steps[-1]["amount"]
        )
        assert [s["kind"] for s in steps] == [
            "start",
            "added",
            "market",
            "income",
            "fees",
            "end",
        ]
        assert fig["your_return"]["basis"] == "whole_period"
        assert body["period"]["yearly"] is False

    def test_a_period_before_history_is_clamped(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _, b = _ledger(session)
        body = _get(admin_client, account=str(b), period="1y")
        assert body["period"]["clamped_from"] == _ago(364).isoformat()
        assert body["period"]["opening_date"] == _ago(20).isoformat()
        assert D(body["figures"]["start_value"]) == D(2000)

    def test_all_since_the_first_value(self, admin_client: TestClient, session: Session) -> None:
        _ledger(session)
        body = _get(admin_client, period="all")
        assert body["period"]["opening_date"] == _ago(400).isoformat()
        assert body["figures"]["your_return"]["basis"] == "yearly"

    def test_a_custom_period_and_as_of(self, admin_client: TestClient, session: Session) -> None:
        _ledger(session)
        body = _get(admin_client, start=_ago(120).isoformat(), end=_ago(30).isoformat())
        assert body["period"]["start"] == _ago(120).isoformat()
        assert body["period"]["end"] == _ago(30).isoformat()
        assert D(body["figures"]["money_added"]) == D(1000)
        resp = admin_client.get(
            "/investments/performance", params={"end": (today() + timedelta(days=1)).isoformat()}
        )
        assert resp.status_code == 422

    def test_the_chart_series(self, admin_client: TestClient, session: Session) -> None:
        _ledger(session)
        body = _get(admin_client, period="1y", chart="true")
        points = body["series"]
        assert 2 <= len(points) <= 400
        last = points[-1]
        assert last["date"] == today().isoformat()
        # The dashed line: start value plus money added and joined.
        assert D(last["put_in"]) == D(5000) + D(1000) + D(2000)
        # The day card's gain: the value less the dashed line.
        assert D(last["gain"]) == D(last["value"]) - D(last["put_in"]) == D(40)
        assert all(D(p["gain"]) == D(p["value"]) - D(p["put_in"]) for p in points)


class TestBenchmark:
    @pytest.mark.parametrize("none", ["", "none", "None"])
    def test_a_caller_can_ask_for_none(
        self, admin_client: TestClient, session: Session, none: str
    ) -> None:
        a, _ = _ledger(session)
        assert _get(admin_client, period="1y", benchmark=none)["benchmarks"] == []
        body = admin_client.get(
            "/holdings/portfolio", params={"period": "1y", "benchmark": none}
        ).json()
        assert body["benchmark"] is None
        (account,) = [x for x in body["accounts"] if x["account_id"] == str(a)]
        line = account["lines"][0]["performance"]
        assert line["vs_benchmark_points"] is None and line["return"]["value"] is not None
        # Left out: the first configured, as before.
        assert [b["symbol"] for b in _get(admin_client, period="1y")["benchmarks"]] == ["SPY"]

    def test_no_provider(self, admin_client: TestClient, session: Session) -> None:
        _ledger(session)
        body = _get(admin_client, period="1y")
        (bench,) = body["benchmarks"]
        assert bench["symbol"] == "SPY" and bench["reason"] == "no_provider"

    def test_pending_until_the_job_fetched_it(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _ledger(session)
        _tiingo(admin_client)
        (bench,) = _get(admin_client, period="1y")["benchmarks"]
        assert bench["reason"] == "pending"

    def test_the_same_deposits_into_a_rising_benchmark(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _ledger(session)
        _tiingo(admin_client)
        _provider_closes(session, "QBENCH", 380, daily="1.0002")
        session.commit()
        body = _get(admin_client, period="1y", benchmark="QBENCH")
        (bench,) = body["benchmarks"]
        assert bench["reason"] is None and bench["price_only"] is False
        # Flat investments against a benchmark that rose: you did worse.
        assert D(bench["difference_points"]) < 0
        assert D(bench["difference_value"]) < 0
        assert D(bench["end_value"]) > D(body["figures"]["end_value"])

    def test_at_most_two(self, admin_client: TestClient, session: Session) -> None:
        _ledger(session)
        resp = admin_client.get(
            "/investments/performance",
            params=[("benchmark", "A1"), ("benchmark", "B1"), ("benchmark", "C1")],
        )
        assert resp.status_code == 422


class TestBreakdowns:
    def test_by_account(self, admin_client: TestClient, session: Session) -> None:
        a, b = _ledger(session)
        rows = _get(admin_client, period="1y", breakdown="account")["rows"]
        assert [r["key"] for r in rows] == [str(a), str(b)]
        assert rows[1]["since"] == _ago(20).isoformat()

    def test_by_holding_adds_up_with_cash_and_other(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _ledger(session)
        body = _get(admin_client, period="1y", breakdown="holding")
        rows = body["rows"]
        assert rows[-1]["kind"] == "other"
        holding = next(r for r in rows if r["key"] == "QHOLD")
        assert D(holding["end_value"]) == D(3000)
        for field in ("start_value", "end_value", "gain"):
            assert sum(D(r[field]) for r in rows) == D(body["figures"][field]), field

    def test_a_holding_row_names_the_security_and_its_one_account(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _, b = _ledger(session)
        service.record_position(
            session,
            account_ref=str(b),
            symbol="QTWO",
            quantity=D(5),
            as_of=_ago(10),
            name="Example Two Fund",
            token=None,
        )
        _close(session, "QTWO", "20", _ago(30))
        service.record_position(
            session, account_ref=str(b), symbol="QHOLD", quantity=D(1), as_of=_ago(5), token=None
        )
        session.commit()
        rows = {r["key"]: r for r in _get(admin_client, period="1y", breakdown="holding")["rows"]}
        assert rows["QTWO"]["name"] == "Example Two Fund"
        assert rows["QTWO"]["account_id"] == str(b)
        # Held in two accounts: no one account; no name recorded: the symbol.
        assert rows["QHOLD"]["account_id"] is None and rows["QHOLD"]["name"] == "QHOLD"
        assert rows["other"].get("account_id") is None


class TestRowSpans:
    """Each row is figured over its own span (review, blocker): from the later
    of the period's start and its first value, to the earlier of the
    period's end and the day before it closed, so a row, the account's own
    read and its portfolio line agree."""

    def _ledger(self, session: Session, *, close_old: bool) -> tuple[uuid.UUID, uuid.UUID]:
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "90000", _ago(500))
        old = _account(session, "Old")
        _transfer(session, checking, old, "5000", _ago(450))
        new = _account(session, "New")
        _transfer(session, checking, new, "10000", _ago(91))
        _flat(session, new, "income.dividends", "500", _ago(10))
        if close_old:
            _transfer(session, old, checking, "5000", _ago(200))
        session.commit()
        if close_old:
            ledger.close_account(
                session,
                account_id=old.id,
                adjustment_category=None,
                token=None,
                closed_on=_ago(200),
            )
            session.commit()
        return old.id, new.id

    @staticmethod
    def _rows(admin_client: TestClient, period: str) -> dict[str, dict]:  # type: ignore[type-arg]
        body = _get(admin_client, period=period, breakdown="account")
        return {r["key"]: r for r in body["rows"]}

    def test_an_account_that_joined_partway(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _old, new = self._ledger(session, close_old=False)
        own = _get(admin_client, account=str(new), period="1y")["figures"]["your_return"]
        assert own["basis"] == "whole_period" and D(own["value"]) == D("5.00")
        row = self._rows(admin_client, "1y")[str(new)]
        assert row["return"] == own
        assert D(row["gain"]) == D(500)
        # Longer than a year, a span of 91 days: still a whole-period return.
        long_row = self._rows(admin_client, "3y")[str(new)]
        assert long_row["return"] == own

    def test_a_closed_account_beside_one_that_joined(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """Probe 2: the breakdown row equals the portfolio's account line."""
        old, new = self._ledger(session, close_old=True)
        rows = self._rows(admin_client, "1y")
        own = _get(admin_client, account=str(new), period="1y")["figures"]["your_return"]
        assert rows[str(new)]["return"] == own and D(own["value"]) == D("5.00")
        body = admin_client.get("/holdings/portfolio", params={"period": "1y"}).json()
        (line,) = [x for x in body["accounts"] if x["account_id"] == str(new)]
        assert line["performance"]["return"] == rows[str(new)]["return"]
        assert D(line["performance"]["gain"]) == D(rows[str(new)]["gain"])
        # The closed account's row ends the day before it closed.
        assert rows[str(old)]["return"]["basis"] == "whole_period"
        assert D(rows[str(old)]["gain"]) == 0

    def test_a_tax_types_row_is_its_own_read(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _old, new = self._ledger(session, close_old=False)
        ledger.update_account(
            session, account_id=new, investment_kind="roth_ira", actor_token_id=None
        )
        session.commit()
        rows = {
            r["key"]: r for r in _get(admin_client, period="1y", breakdown="tax_treatment")["rows"]
        }
        own = _get(admin_client, tax_treatment="tax_free", period="1y")["figures"]
        assert rows["tax_free"]["return"] == own["your_return"]
        assert D(own["your_return"]["value"]) == D("5.00")


class TestHoldingSpans:
    """A holding is figured over its own span (review, blocker): bought
    partway, it opens on the first day it is held; sold out, it ends on the
    day it was sold. A holding row, the holding's own read and its
    portfolio line agree."""

    def _ledger(self, session: Session) -> uuid.UUID:
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "90000", _ago(500))
        broker = _account(session, "Broker")
        _transfer(session, checking, broker, "40000", _ago(450))
        _close(session, "QOLD", "50", _ago(460))
        old = _position(session, broker, "QOLD", "0", _ago(449))
        _event(session, old, "buy", "100", _ago(449), price=D(50), funded_from="cash")
        _close(session, "QNEW", "100", _ago(91))
        _close(session, "QNEW", "105", _ago(5))
        new = _position(session, broker, "QNEW", "0", _ago(91))
        _event(session, new, "buy", "100", _ago(91), price=D(100), funded_from="cash")
        _close(session, "QSOLD", "100", _ago(91))
        _close(session, "QSOLD", "105", _ago(35))
        sold = _position(session, broker, "QSOLD", "0", _ago(91))
        _event(session, sold, "buy", "100", _ago(91), price=D(100), funded_from="cash")
        _event(session, sold, "sell", "100", _ago(30), price=D(105), proceeds_to="cash")
        session.commit()
        return broker.id

    def test_a_holding_bought_partway(self, admin_client: TestClient, session: Session) -> None:
        broker = self._ledger(session)
        rows = {r["key"]: r for r in _get(admin_client, period="1y", breakdown="holding")["rows"]}
        assert rows["QNEW"]["return"]["value"] == "5.00"
        assert rows["QNEW"]["return"]["basis"] == "whole_period"
        own = _get(admin_client, account=str(broker), symbol="QNEW", period="1y")
        assert own["figures"]["your_return"]["value"] == "5.00"
        assert own["holding"]["return"]["value"] == "5.00"
        assert own["period"]["clamped_from"] is not None
        body = admin_client.get("/holdings/portfolio", params={"period": "1y"}).json()
        (account,) = body["accounts"]
        (line,) = [x for x in account["lines"] if x["symbol"] == "QNEW"]
        assert line["performance"]["return"]["value"] == "5.00"
        # Longer than a year, a span of 91 days: still a whole-period return.
        long_rows = _get(admin_client, period="3y", breakdown="holding")["rows"]
        (long_row,) = [r for r in long_rows if r["key"] == "QNEW"]
        assert long_row["return"] == rows["QNEW"]["return"]

    def test_a_holding_sold_out_partway(self, admin_client: TestClient, session: Session) -> None:
        broker = self._ledger(session)
        rows = {r["key"]: r for r in _get(admin_client, period="1y", breakdown="holding")["rows"]}
        assert rows["QSOLD"]["return"]["value"] == "5.00"
        own = _get(admin_client, account=str(broker), symbol="QSOLD", period="1y")
        assert own["figures"]["your_return"]["value"] == "5.00"
        # The sale is the day its count changed inside its span (the buy
        # opened it): the chart marks it as taken out.
        assert own["holding"]["changes"] == [
            {"date": _ago(30).isoformat(), "amount": "-10500.0000"}
        ]


class TestHolding:
    def test_a_holding_with_its_own_total_return_and_what_it_paid_out(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _ = _ledger(session)
        _tiingo(admin_client)
        # Constant raw close; one day the total return is +1% (a dividend).
        _provider_closes(session, "QHOLD", 380)
        row = session.get(SecurityPrice, ("QHOLD", _ago(40), "tiingo"))
        assert row is not None
        row.total_return_factor = D("1.01")
        session.commit()
        body = _get(admin_client, account=str(a), symbol="QHOLD", period="1y")
        holding = body["holding"]
        assert D(holding["paid_out"]) == D("30.0000")  # 1% of 3,000 went to cash
        # The price did not move: the gain on it is what it paid out, the
        # same thing its return measures (as on the portfolio's line).
        assert D(holding["gain_on_it"]) == D("30.0000")
        assert holding["security_return"]["value"] == "1.00"
        assert D(holding["return"]["value"]) > 0

    def test_a_holdings_chart_carries_its_price_and_its_own_growth(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """The holding page's chart (#1344 D2): Price is the close in effect
        each day, Growth % the security's own total return from the opening,
        so it ends on the security's return; My value is the holding's."""
        a, _ = _ledger(session)
        _tiingo(admin_client)
        _provider_closes(session, "QHOLD", 380)
        row = session.get(SecurityPrice, ("QHOLD", _ago(40), "tiingo"))
        assert row is not None
        row.total_return_factor = D("1.01")
        _close(session, "QHOLD", "12", _ago(20))  # by hand: it wins its day
        _provider_closes(session, "QBENCH", 380)
        session.commit()
        body = _get(admin_client, account=str(a), symbol="QHOLD", period="1y", chart="true")
        points = {p["date"]: p for p in body["series"]}
        last = body["series"][-1]
        assert D(last["security_growth"]) == D("0.01")
        assert body["holding"]["security_return"]["value"] == "1.00"
        # The security against the benchmark's own total return (flat here).
        assert body["holding"]["benchmark_return"]["value"] == "0.00"
        assert body["holding"]["security_vs_benchmark_points"] == "1.00"
        assert D(body["series"][0]["security_growth"]) == 0
        # The close in effect: the provider's, then the one entered by hand
        # from its day on (the provider's next day is a new close again).
        before = [p for d, p in points.items() if d < _ago(20).isoformat()]
        assert all(D(p["price"]) == D(10) for p in before)
        if _ago(20).isoformat() in points:
            assert D(points[_ago(20).isoformat()]["price"]) == D(12)
        assert D(last["price"]) == D(10)  # yesterday's provider close
        account = _get(admin_client, account=str(a), period="1y", chart="true")
        assert all(p["price"] is None and p["security_growth"] is None for p in account["series"])

    def test_a_hand_tracked_buy_puts_in_what_was_paid(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """A buy that records its price puts into the holding what was paid
        (owner, review of D2): 10 shares at $225.00 with the close at
        $241.40 put in $2,250.00, and the $164.00 bargain is the holding's
        gain, not "Cash and other"'s. The account's own figures are the
        same as before."""
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "50000", _ago(200))
        broker = _account(session, "Broker")
        _transfer(session, checking, broker, "5000", _ago(100))
        _close(session, "QPAID", "241.40", _ago(90))
        position = _position(session, broker, "QPAID", "10", _ago(60))
        _event(session, position, "buy", "10", _ago(30), price=D(225), funded_from="cash")
        session.commit()
        own = _get(admin_client, account=str(broker.id), symbol="QPAID", period="1y")
        # Its first count (entered at the close) and what the buy paid.
        assert D(own["holding"]["money_added"]) == D("2414.00") + D("2250.00")
        assert D(own["holding"]["gain_on_it"]) == D("164.00")
        rows = _get(admin_client, account=str(broker.id), period="1y", breakdown="holding")
        by_key = {r["key"]: r for r in rows["rows"]}
        assert D(by_key["QPAID"]["gain"]) == D("164.00")
        # The account whole: the set at the close counts what it holds.
        assert D(rows["figures"]["gain"]) == D(by_key["QPAID"]["gain"]) + D(by_key["other"]["gain"])
        line = admin_client.get(
            "/holdings/portfolio", params={"account": str(broker.id), "period": "1y"}
        ).json()["accounts"][0]["lines"][0]
        # Over the whole period: the count entered by hand at the close (no
        # price recorded) and what the buy paid.
        assert D(line["performance"]["added"]) == D("2414.00") + D("2250.00")

    def test_shares_from_outside_count_at_the_close_whatever_price_was_typed(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """Second review of D2: shares that came in from outside (no cash
        from the account) with a typed cost far below the close are money
        put in at the close, so the holding gains nothing on arrival and
        "Cash and other" loses nothing."""
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "50000", _ago(200))
        broker = _account(session, "Broker")
        _transfer(session, checking, broker, "1000", _ago(100))
        _close(session, "QGIFT", "200", _ago(90))
        position = _position(session, broker, "QGIFT", "10", _ago(60))
        _event(session, position, "buy", "100", _ago(30), price=D(20), funded_from="none")
        session.commit()
        rows = _get(admin_client, account=str(broker.id), period="1y", breakdown="holding")
        by_key = {r["key"]: r for r in rows["rows"]}
        assert D(by_key["QGIFT"]["gain"]) == 0
        assert D(by_key["other"]["gain"]) == 0
        own = _get(admin_client, account=str(broker.id), symbol="QGIFT", period="1y")
        assert D(own["holding"]["gain_on_it"]) == 0

    def test_a_holding_bought_in_the_period_counts_what_its_first_buy_paid(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """Second review of D2: a holding that starts from nothing opens on
        the day before its first buy, so that buy is put in at what was paid:
        100 at $18.00 plus $5.00, then 40 sold at $22.00 less $3.00, 60 left
        at $21.00 ($1,260.00), a gain of $332.00 in its row and its own read
        alike."""
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "50000", _ago(200))
        broker = _account(session, "Broker")
        _transfer(session, checking, broker, "5000", _ago(100))
        _close(session, "QNEWB", "20", _ago(90))
        _close(session, "QNEWB", "21", _ago(10))
        position = _position(session, broker, "QNEWB", "0", _ago(80))
        _event(
            session, position, "buy", "100", _ago(60), price=D(18), fees=D(5), funded_from="cash"
        )
        _event(
            session, position, "sell", "40", _ago(30), price=D(22), fees=D(3), proceeds_to="cash"
        )
        session.commit()
        rows = _get(admin_client, account=str(broker.id), period="1y", breakdown="holding")
        row = next(r for r in rows["rows"] if r["key"] == "QNEWB")
        own = _get(admin_client, account=str(broker.id), symbol="QNEWB", period="1y")
        assert D(row["gain"]) == D(own["holding"]["gain_on_it"]) == D("332.00")
        assert D(own["holding"]["money_added"]) == D("1805.00") - D("877.00")
        assert row["return"] == own["holding"]["return"]
        # Its first held day, not the zero day before it.
        assert own["period"]["opening_date"] == _ago(60).isoformat()

    def test_a_holding_not_held_in_the_period_says_so_by_code(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """The holding page tells "not held in this period" from any other
        refusal by its code (second review of D2)."""
        a, _ = _ledger(session)
        resp = admin_client.get(
            "/investments/performance", params={"account": str(a), "symbol": "QNONE"}
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "not_held"
        bad = admin_client.get(
            "/investments/performance",
            params={"account": str(a), "symbol": "QHOLD", "benchmark": ["A", "B", "C"]},
        )
        assert bad.status_code == 422 and isinstance(bad.json()["detail"], str)

    def test_a_holding_needs_its_data(self, admin_client: TestClient, session: Session) -> None:
        a, _ = _ledger(session)
        body = _get(admin_client, account=str(a), symbol="QHOLD", period="1y")
        holding = body["holding"]
        assert holding["paid_out"] is None
        assert D(holding["gain_on_it"]) == 0  # without the data, the price alone
        assert holding["security_return"]["reason"] == perf.NO_TOTAL_RETURN


class TestLot:
    def test_a_lot_across_a_later_split_through_the_lot_reader(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """Review S4: the lot's original basis and quantity, its acquisition
        day's raw close, a 2:1 split after; total return 10%."""
        _tiingo(admin_client)
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "50000", _ago(200))
        broker = _account(session, "Broker")
        _transfer(session, checking, broker, "5000", _ago(150))
        _close(session, "QLOT", "100", _ago(120))
        _close(session, "QLOT", "55", _ago(30))
        position = _position(session, broker, "QLOT", "0", _ago(119))
        service.record_event(
            session,
            position_id=position,
            kind="buy",
            occurred_on=_ago(100),
            quantity=D(10),
            price=D(100),
            funded_from="cash",
            lot=service.LotSpec(),
            token=None,
        )
        service.record_split(
            session,
            position_id=position,
            occurred_on=_ago(30),
            numerator=2,
            denominator=1,
            token=None,
        )
        # The provider's split-neutral index: +10% from the purchase to today.
        for n, factor in ((100, None), (60, "1.05"), (5, "1.047619047619047619")):
            session.add(
                SecurityPrice(
                    symbol="QLOT",
                    price_date=_ago(n),
                    source="tiingo",
                    close=D(100 if n > 30 else 55),
                    total_return_factor=D(factor) if factor else None,
                )
            )
        session.commit()
        for n in range(110, 0, -1):  # a second benchmark, rising 0.1% a day
            session.add(
                SecurityPrice(
                    symbol="QTWO",
                    price_date=_ago(n),
                    source="tiingo",
                    close=D(10),
                    total_return_factor=None if n == 110 else D("1.001"),
                )
            )
        _provider_closes(session, "QBENCH", 110)
        session.commit()
        lot_id = admin_client.get(f"/positions/{position}/lots").json()["lots"][0]["id"]
        body = admin_client.get(
            "/investments/performance",
            params=[("lot", lot_id), ("benchmark", "QBENCH"), ("benchmark", "QTWO")],
        ).json()
        # Review B2: each benchmark carries its own rate.
        first, second = body["benchmarks"]
        assert first["return"]["value"] == "0.00"
        assert D(second["return"]["value"]) > 0
        lot = body["lot"]
        assert D(lot["remaining"]) == D(20)
        assert D(lot["unrealized_gain"]) == D("100.0000")  # 20 x 55 - 1,000
        assert lot["total_return"]["value"] == "10.00"
        assert body["scope"]["kind"] == "lot"


class TestLotReturns:
    """The holding page's Lots card (#1344 D2): each lot's total return and
    the benchmark's over the lot's own days, from its purchase to today or to
    its sale, in the lots read itself (indexes read once per request)."""

    def _lots(self, admin_client: TestClient, session: Session) -> uuid.UUID:
        _tiingo(admin_client)
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "50000", _ago(200))
        broker = _account(session, "Broker")
        _transfer(session, checking, broker, "5000", _ago(150))
        _close(session, "QLOT", "100", _ago(120))
        position = _position(session, broker, "QLOT", "0", _ago(119))
        for n, quantity in ((100, 10), (80, 5)):
            service.record_event(
                session,
                position_id=position,
                kind="buy",
                occurred_on=_ago(n),
                quantity=D(quantity),
                price=D(100),
                funded_from="cash",
                lot=service.LotSpec(),
                token=None,
            )
        # The newer lot is sold 40 days ago.
        service.record_event(
            session,
            position_id=position,
            kind="sell",
            occurred_on=_ago(40),
            quantity=D(5),
            price=D(100),
            proceeds_to="cash",
            allocation=service.AllocationRequest(method="lifo"),
            token=None,
        )
        # A flat raw close every day; the total return steps 5% (60 days
        # ago) and 2% (5 days ago).
        steps = {100: None, 60: "1.05", 5: "1.02"}
        for n in range(100, 0, -1):
            factor = steps.get(n, "1")
            session.add(
                SecurityPrice(
                    symbol="QLOT",
                    price_date=_ago(n),
                    source="tiingo",
                    close=D(100),
                    total_return_factor=D(factor) if factor else None,
                )
            )
        for n in range(110, 0, -1):  # a benchmark rising 0.1% a day
            session.add(
                SecurityPrice(
                    symbol="QTWO",
                    price_date=_ago(n),
                    source="tiingo",
                    close=D(10),
                    total_return_factor=None if n == 110 else D("1.001"),
                )
            )
        _provider_closes(session, "QBENCH", 110)
        session.commit()
        return position

    def test_each_lot_over_its_own_days(self, admin_client: TestClient, session: Session) -> None:
        position = self._lots(admin_client, session)
        page = admin_client.get(
            f"/positions/{position}/lots",
            params={"returns": "true", "show_closed": "true", "benchmark": "QTWO"},
        ).json()
        assert page["benchmark"] == "QTWO"
        by_day = {lot["acquired_on"]: lot for lot in page["lots"]}
        held = by_day[_ago(100).isoformat()]
        sold = by_day[_ago(80).isoformat()]
        assert held["total_return"]["value"] == "7.10"  # 1.05 x 1.02, to today
        assert sold["total_return"]["value"] == "5.00"  # to the sale: 1.05 only
        # The benchmark over the same days: its 99 closes since (none today),
        # and 40 days.
        assert held["benchmark_return"]["value"] == "10.40"
        assert sold["benchmark_return"]["value"] == "4.08"
        default = admin_client.get(f"/positions/{position}/lots", params={"returns": "true"})
        assert default.json()["benchmark"] == "QBENCH"
        (only,) = default.json()["lots"]
        assert only["benchmark_return"]["value"] == "0.00"

    def test_a_sold_lots_own_read_runs_to_its_sale(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """The lot's own read and the Lots card agree: a sold lot runs to its
        sale day (review of D2)."""
        position = self._lots(admin_client, session)
        page = admin_client.get(
            f"/positions/{position}/lots",
            params={"returns": "true", "show_closed": "true", "benchmark": "QTWO"},
        ).json()
        sold = next(lot for lot in page["lots"] if lot["acquired_on"] == _ago(80).isoformat())
        own = admin_client.get(
            "/investments/performance", params={"lot": sold["id"], "benchmark": "QTWO"}
        ).json()
        assert own["lot"]["total_return"] == sold["total_return"]
        assert own["lot"]["total_return"]["value"] == "5.00"
        assert (
            own["lot"]["benchmark_return"]["value"] == sold["benchmark_return"]["value"] == "4.08"
        )
        assert own["period"]["end"] == _ago(40).isoformat()

    def test_a_lots_own_read_withholds_its_figures_with_amounts(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """One lot's figures are a single holding's amounts: withheld with
        amounts, as the lots read withholds them (review of D2)."""
        position = self._lots(admin_client, session)
        (lot,) = admin_client.get(f"/positions/{position}/lots").json()["lots"]
        hidden = admin_client.get(
            "/investments/performance", params={"lot": lot["id"], "withhold": "amount"}
        ).json()
        for key in ("total_return", "benchmark_return", "unrealized_gain", "remaining_basis"):
            assert key not in hidden["lot"], key
        shown = _get(admin_client, lot=lot["id"])
        assert shown["lot"]["total_return"]["value"] == "7.10"

    def test_only_when_asked_and_withheld_with_amounts(
        self, admin_client: TestClient, session: Session
    ) -> None:
        position = self._lots(admin_client, session)
        (plain,) = admin_client.get(f"/positions/{position}/lots").json()["lots"]
        assert plain["total_return"] is None and plain["benchmark_return"] is None
        none = admin_client.get(
            f"/positions/{position}/lots", params={"returns": "true", "benchmark": "none"}
        ).json()
        assert none["benchmark"] is None
        assert none["lots"][0]["total_return"]["value"] == "7.10"
        assert none["lots"][0]["benchmark_return"] is None
        hidden = admin_client.get(
            f"/positions/{position}/lots", params={"returns": "true", "withhold": "amount"}
        ).json()
        assert "total_return" not in hidden["lots"][0]
        assert "benchmark_return" not in hidden["lots"][0]

    def test_a_lot_dated_before_a_split_its_shares_come_after(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """Review of D2: a lot acquired before a 40:1 split but opened after
        it (by a buy the broker dates earlier) holds post-split shares at its
        post-split cost; the acquisition day's raw close is put on the same
        shares (divided by the split between them), so its return is the
        security's 10%, not about 4,300%. The same in the lot's own read."""
        _tiingo(admin_client)
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "50000", _ago(200))
        broker = _account(session, "Broker")
        _transfer(session, checking, broker, "20000", _ago(150))
        _close(session, "QSPL", "1000", _ago(120))
        _close(session, "QSPL", "27.5", _ago(30))
        position = _position(session, broker, "QSPL", "1", _ago(119))
        service.record_split(
            session,
            position_id=position,
            occurred_on=_ago(30),
            numerator=40,
            denominator=1,
            token=None,
        )
        service.record_event(
            session,
            position_id=position,
            kind="buy",
            occurred_on=_ago(20),
            quantity=D(400),
            price=D(25),
            funded_from="cash",
            lot=service.LotSpec(acquired_on=_ago(100)),
            token=None,
        )
        # The provider's split-neutral index: +10% from the purchase to today.
        for n, factor in ((100, None), (60, "1.05"), (5, "1.047619047619047619")):
            session.add(
                SecurityPrice(
                    symbol="QSPL",
                    price_date=_ago(n),
                    source="tiingo",
                    close=D(1000 if n > 30 else "27.5"),
                    total_return_factor=D(factor) if factor else None,
                )
            )
        _provider_closes(session, "QBENCH", 110)
        session.commit()
        page = admin_client.get(f"/positions/{position}/lots", params={"returns": "true"}).json()
        (lot,) = page["lots"]
        assert lot["acquired_on"] == _ago(100).isoformat()
        assert lot["total_return"]["value"] == "10.00"
        own = _get(admin_client, lot=lot["id"])
        assert own["lot"]["total_return"]["value"] == "10.00"

    def test_a_lot_without_basis_and_a_sale_reversed(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """A lot whose cost is unknown has no return (no_basis), never a
        guess; a lot whose sale was reversed is open again and runs to
        today."""
        position = self._lots(admin_client, session)
        from purser.models import PositionEvent

        sell = session.execute(
            select(PositionEvent).where(
                PositionEvent.position_id == position, PositionEvent.kind == "sell"
            )
        ).scalar_one()
        service.reverse_event(session, event_id=sell.id, token=None)
        service.record_event(
            session,
            position_id=position,
            kind="buy",
            occurred_on=_ago(10),
            quantity=D(3),
            funded_from="none",
            lot=service.LotSpec(),
            token=None,
        )
        session.commit()
        page = admin_client.get(f"/positions/{position}/lots", params={"returns": "true"}).json()
        by_day = {lot["acquired_on"]: lot for lot in page["lots"]}
        assert by_day[_ago(80).isoformat()]["total_return"]["value"] == "7.10"  # to today again
        unknown = by_day[_ago(10).isoformat()]["total_return"]
        assert unknown["value"] is None and unknown["reason"] == perf.NO_BASIS

    def test_a_benchmark_that_is_not_a_ticker_is_refused(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """A benchmark that is not a ticker (a description, a typo) is a 422
        naming the rule, never a server error (as main's #1378 for lines)."""
        position = self._lots(admin_client, session)
        resp = admin_client.get(
            f"/positions/{position}/lots",
            params={"returns": "true", "benchmark": "Example Total Market Fund"},
        )
        assert resp.status_code == 422, resp.text
        assert "not a ticker" in resp.text

    def test_the_lots_read_follows_the_benchmark_setting(self, admin_client: TestClient) -> None:
        """Its default benchmark is a setting: a change to it refreshes the
        Lots card through /live (review of D2)."""
        from purser.live.topics import OPENAPI_KEY, SETTINGS

        spec = admin_client.app.openapi()  # type: ignore[attr-defined]
        declared = spec["paths"]["/positions/{position_id}/lots"]["get"][OPENAPI_KEY]
        assert SETTINGS in declared["topics"]


def _feed_set(
    session: Session, account: Account, n: int, symbol: str, quantity: int, value: int
) -> None:
    session.add(
        HoldingsSnapshot(
            account_id=account.id,
            as_of=_ago(n),
            symbol=symbol,
            quantity=D(quantity),
            market_value=D(value),
            source="feed",
        )
    )


class TestPaidOutOnADayTheSharesMove:
    """What a security paid out on a day is the day's residual against its
    own total return less the value of the shares that arrived or left that
    day, whatever else happened that day (decision 466).

    Every ledger here stores the provider's closes first, so the projection
    writes a set on each of them, as after the price job."""

    def _broker(self, admin_client: TestClient, session: Session) -> Account:
        _tiingo(admin_client)
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "50000", _ago(500))
        broker = _account(session, "Broker")
        _transfer(session, checking, broker, "20000", _ago(120))
        return broker

    def _closes(
        self,
        session: Session,
        symbol: str,
        closes: dict[int, str],
        dividends: dict[int, str],
        *,
        first: int = 110,
        splits: dict[int, int] | None = None,
    ) -> None:
        """A provider close every day from ``first`` days ago to yesterday:
        ``closes`` gives the close from a day on, ``dividends`` what one
        share paid on its ex-date. The factor is the provider's: the close
        and the dividend over the close before, in the same shares."""
        before: Decimal | None = None
        close = D(closes[first])
        for n in range(first, 0, -1):
            close = D(closes.get(n, close))
            factor = None
            if before is not None:
                split = (splits or {}).get(n, 1)
                factor = split * (close + D(dividends.get(n, "0"))) / before
            session.add(
                SecurityPrice(
                    symbol=symbol,
                    price_date=_ago(n),
                    source="tiingo",
                    close=close,
                    total_return_factor=factor,
                )
            )
            before = close
        session.flush()

    def _own(self, admin_client: TestClient, broker: Account, symbol: str) -> dict:  # type: ignore[type-arg]
        """The holding's own figures, once they agree with its row in the
        breakdown by holding and with its portfolio line."""
        account = str(broker.id)
        page = _get(admin_client, account=account, symbol=symbol, period="1y")
        own, fig = page["holding"], page["figures"]
        body = _get(admin_client, account=account, period="1y", breakdown="holding")
        (row,) = [r for r in body["rows"] if r["key"] == symbol]
        portfolio = admin_client.get(
            "/holdings/portfolio", params={"account": account, "period": "1y"}
        ).json()
        for line in portfolio["accounts"][0]["lines"]:
            if line["symbol"] == symbol:  # a holding sold out has none
                assert D(line["performance"]["gain"]) == D(own["gain_on_it"])
                assert line["performance"]["return"] == own["return"]
        assert D(row["gain"]) == D(own["gain_on_it"])
        assert D(row["money_added"]) + D(row["joined"]) == D(own["money_added"])
        # A holding bought in the period starts on what its first day put in.
        assert D(fig["start_value"]) + D(fig["money_added"]) + D(fig["joined"]) == (
            D(row["start_value"]) + D(row["money_added"]) + D(row["joined"])
        )
        assert row["return"] == own["return"]
        paid = [x.get("paid_out") for x in (row, own)]
        assert paid == [None, None] or D(paid[0]) == D(paid[1])
        # Nothing counts twice: the rows still add up to the account.
        assert sum(D(r["gain"]) for r in body["rows"]) == D(body["figures"]["gain"])
        return own  # type: ignore[no-any-return]

    def test_a_dividend_reinvested_on_its_ex_date(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """300 shares at 10.00 pay 0.10 each, and the count is 303 the same
        day: 30.00 paid out, and a gain of 30.00."""
        broker = self._broker(admin_client, session)
        self._closes(session, "QREINV", {110: "10"}, {40: "0.10"})
        position = _position(session, broker, "QREINV", "300", _ago(100))
        _event(session, position, "set_quantity", "303", _ago(40))
        session.commit()
        own = self._own(admin_client, broker, "QREINV")
        assert D(own["paid_out"]) == D(30)
        assert D(own["gain_on_it"]) == D(30)
        # What was put in is the same: the first count and the new shares.
        assert D(own["money_added"]) == D(3030)
        # To the account a count entered by hand is money added, no income:
        # its gain is 0, and the row for the rest answers for the difference.
        body = _get(admin_client, account=str(broker.id), period="1y", breakdown="holding")
        assert D(body["figures"]["gain"]) == 0
        assert D(body["rows"][-1]["gain"]) == D(-30)

    @pytest.mark.parametrize(
        ("kind", "shares", "extra", "gain"),
        [
            # Bought with cash at 10.30 while the close was 10.40: the price
            # (100 x 0.40), the dividend (100 x 0.20) and the bargain
            # (10 x 0.10) are all the holding's gain.
            ("buy", "10", {"price": D("10.30"), "funded_from": "cash"}, "61"),
            # In kind: the new shares count at the close, so no bargain.
            ("buy", "10", {"price": D("10.30"), "funded_from": "none"}, "60"),
            (
                "vest",
                "10",
                {
                    "price": D("10.40"),
                    "gross_quantity": D(10),
                    "withheld_quantity": D(0),
                },
                "60",
            ),
            # Sold to zero at 10.50, above the close: + 100 x 0.10.
            ("sell", "100", {"price": D("10.50"), "proceeds_to": "cash"}, "70"),
            ("sell", "40", {"price": D("10.50"), "proceeds_to": "cash"}, "64"),
            ("transfer_out", "100", {}, "60"),
        ],
    )
    def test_shares_that_move_on_an_ex_date(
        self,
        admin_client: TestClient,
        session: Session,
        kind: str,
        shares: str,
        extra: dict[str, object],
        gain: str,
    ) -> None:
        """The dividend is paid on the 100 shares held the day before,
        whatever arrives or leaves that day; a trade's own price stays the
        holding's gain and is never read as a dividend."""
        broker = self._broker(admin_client, session)
        self._closes(session, "QMOVE", {110: "10", 40: "10.40"}, {40: "0.20"})
        position = _position(session, broker, "QMOVE", "100", _ago(100))
        _event(session, position, kind, shares, _ago(40), **extra)
        session.commit()
        own = self._own(admin_client, broker, "QMOVE")
        assert D(own["paid_out"]) == D(20)
        assert D(own["gain_on_it"]) == D(gain)

    def test_a_money_market_fund_gains_what_it_paid(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """At a constant 1.00 every dividend buys shares on its own day: over
        six months the gain is the dividends' sum, on the holding and on the
        account, and "Cash and other" carries none of it."""
        broker = self._broker(admin_client, session)
        days = [110, 90, 70, 50, 30, 10]
        self._closes(session, "QMMKT", {115: "1"}, dict.fromkeys(days, "0.004"), first=115)
        position = _position(session, broker, "QMMKT", "0", _ago(114))
        _event(session, position, "buy", "10000", _ago(112), price=D(1), funded_from="cash")
        held, dividends = D(10000), D(0)
        for n in days:
            paid = (held * D("0.004")).quantize(D("0.01"))
            _flat(session, broker, "income.dividends", str(paid), _ago(n))
            _event(session, position, "buy", str(paid), _ago(n), price=D(1), funded_from="cash")
            held, dividends = held + paid, dividends + paid
        session.commit()
        own = self._own(admin_client, broker, "QMMKT")
        assert abs(D(own["paid_out"]) - dividends) < D("0.05")  # cents rounded six times
        assert D(own["gain_on_it"]) == D(own["paid_out"])
        body = _get(admin_client, account=str(broker.id), period="1y", breakdown="holding")
        assert D(body["figures"]["gain"]) == dividends
        other = body["rows"][-1]
        assert other["kind"] == "other" and abs(D(other["gain"])) < D("0.05")

    def test_reinvested_on_the_ex_date_or_the_day_after_gains_the_same(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """The price moves over the months but not between an ex-date and the
        day after: the day a reinvestment is dated changes no figure."""
        broker = self._broker(admin_client, session)
        closes = {110: "20", 91: "21.50", 80: "22", 61: "19.80", 50: "20.40", 31: "23", 12: "22.7"}
        dividends = {90: "0.31", 60: "0.28", 30: "0.35"}
        figures = []
        for symbol, later in (("QSAME", 0), ("QNEXT", 1)):
            self._closes(session, symbol, closes, dividends)
            position = _position(session, broker, symbol, "250", _ago(100))
            held = D(250)
            for n, per_share in dividends.items():
                close = D(closes[n + 1])
                held += (held * D(per_share) / close).quantize(D("0.0001"))
                _event(session, position, "set_quantity", str(held), _ago(n - later))
            session.commit()
            figures.append(self._own(admin_client, broker, symbol))
        same, after = figures
        assert D(same["paid_out"]) > D(230)
        for field in ("paid_out", "gain_on_it", "money_added"):
            assert abs(D(same[field]) - D(after[field])) <= D("0.01"), field

    @pytest.mark.parametrize("reinvested", [False, True])
    def test_a_split_on_an_ex_date(
        self, admin_client: TestClient, session: Session, reinvested: bool
    ) -> None:
        """A 2:1 split puts nothing in; the 200 shares after it paid 0.05
        each, reinvested that day or not."""
        broker = self._broker(admin_client, session)
        self._closes(session, "QSPDV", {110: "10", 40: "5"}, {40: "0.05"}, splits={40: 2})
        position = _position(session, broker, "QSPDV", "100", _ago(100))
        service.record_split(
            session,
            position_id=position,
            occurred_on=_ago(40),
            numerator=2,
            denominator=1,
            token=None,
        )
        if reinvested:
            _event(session, position, "set_quantity", "202", _ago(40))
        session.commit()
        own = self._own(admin_client, broker, "QSPDV")
        assert D(own["paid_out"]) == D(10)
        assert D(own["gain_on_it"]) == D(10)
        assert D(own["money_added"]) == D(1010 if reinvested else 1000)
        assert len(own["changes"]) == (1 if reinvested else 0)

    def test_a_feed_split_on_an_ex_date(self, admin_client: TestClient, session: Session) -> None:
        self._broker(admin_client, session)
        self._closes(session, "QSPFD", {110: "100", 40: "50"}, {40: "0.50"}, splits={40: 2})
        plan = _account(session, "Plan", manual=False)
        for n in range(60, -1, -1):
            _feed_set(session, plan, n, "QSPFD", 10 if n > 40 else 20, 1000)
        session.commit()
        own = self._own(admin_client, plan, "QSPFD")
        assert D(own["paid_out"]) == D(10)  # 20 x 0.50
        assert D(own["gain_on_it"]) == D(10)
        assert D(own["money_added"]) == 0 and own["changes"] == []

    def test_a_switch_of_source_on_an_ex_date_joins_the_whole_step(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """The day an account's holdings go from the bank's to hand
        tracking, the step between the two records is the account joining
        again: neither the market nor a dividend is read out of it. The
        dividend 10 days later counts."""
        self._broker(admin_client, session)
        self._closes(session, "QSWIT", {110: "10", 40: "11"}, {40: "0.10", 30: "0.30"})
        plan = _account(session, "Plan", manual=False)
        for n in range(60, 40, -1):
            _feed_set(session, plan, n, "QSWIT", 100, 1000)
        session.flush()
        ledger.update_account(
            session, account_id=plan.id, holdings_source="manual", actor_token_id=None
        )
        _position(session, plan, "QSWIT", "100", _ago(40))
        session.commit()
        own = self._own(admin_client, plan, "QSWIT")
        assert D(own["paid_out"]) == D(30)
        assert D(own["gain_on_it"]) == D(30)
        # The step, 1,000.00 to 1,100.00, is the page's money added (#1762).
        fig = _get(admin_client, account=str(plan.id), symbol="QSWIT", period="1y")["figures"]
        assert (D(fig["start_value"]), D(fig["money_added"])) == (1000, 100)

    @pytest.mark.parametrize(
        ("held", "closes", "dividends", "trades", "gain", "paid_out"),
        [
            # A first purchase at 9.90 against a close of 10.00.
            ("0", {}, {}, [("buy", "40", 40, "9.90", 38, "0")], "4", "0"),
            # And another trade on the very day that cash lands.
            (
                "0",
                {},
                {},
                [("buy", "40", 40, "9.90", 39, "0"), ("buy", "10", 39, "9.90", 39, "0")],
                "5",
                "0",
            ),
            (
                "0",
                {},
                {},
                [("buy", "40", 40, "9.90", 39, "0"), ("buy", "10", 39, "9.90", 38, "0")],
                "5",
                "0",
            ),
            (
                "0",
                {},
                {},
                [("buy", "40", 40, "9.90", 39, "0"), ("sell", "40", 39, "10", 38, "0")],
                "4",
                "0",
            ),
            # More shares, with a fee: 40 x 0.10 less 3.00.
            ("100", {}, {}, [("buy", "40", 40, "9.90", 38, "3")], "1", "0"),
            # Sold, in part and to zero.
            ("100", {}, {}, [("sell", "40", 40, "10", 38, "0")], "0", "0"),
            ("100", {}, {}, [("sell", "100", 40, "10", 38, "2")], "-2", "0"),
            # Still on its way today.
            ("0", {}, {}, [("buy", "40", 1, "9.90", -1, "0")], "4", "0"),
            ("100", {}, {}, [("sell", "40", 0, "10", -2, "0")], "0", "0"),
            ("100", {}, {}, [("sell", "100", 0, "10", -2, "0")], "0", "0"),
            # The price rises 1.00, or the security pays 0.10, before the cash
            # lands: on the shares held, never on the cash.
            ("100", {39: "11"}, {}, [("sell", "40", 40, "10", 38, "0")], "60", "0"),
            ("0", {39: "11"}, {}, [("buy", "40", 40, "10", 38, "0")], "40", "0"),
            ("100", {}, {39: "0.10"}, [("sell", "40", 40, "10", 38, "0")], "6", "6"),
        ],
    )
    def test_a_trade_whose_cash_lands_on_a_later_day(
        self,
        admin_client: TestClient,
        session: Session,
        held: str,
        closes: dict[int, str],
        dividends: dict[int, str],
        trades: list[tuple[str, str, int, str, int, str]],
        gain: str,
        paid_out: str,
    ) -> None:
        """The holdings set carries a trade's cash in the holding's row until
        it lands (decision 104). It is the account's cash: the holding
        neither gains nor pays it out, on the trade's day, the day it lands
        or between (#1718)."""
        broker = self._broker(admin_client, session)
        self._closes(session, "QLATE", {110: "10", **closes}, dividends)
        position = _position(session, broker, "QLATE", held, _ago(100))
        for kind, shares, on, price, lands, fees in trades:
            side = {"funded_from": "cash"} if kind == "buy" else {"proceeds_to": "cash"}
            _event(
                session,
                position,
                kind,
                shares,
                _ago(on),
                price=D(price),
                fees=D(fees),
                settle_on=_ago(lands),
                **side,
            )
        session.commit()
        own = self._own(admin_client, broker, "QLATE")
        assert D(own["gain_on_it"]) == D(gain)
        assert D(own["paid_out"]) == D(paid_out)

    def test_a_line_with_cash_in_transit_is_figured_on_its_shares(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """40 of 100 shares sold today, the cash two days away: the line is
        still worth both, its performance is the 60 shares' (600.00 put in,
        no gain) and the 400.00 is in "Cash and other"."""
        broker = self._broker(admin_client, session)
        self._closes(session, "QTRAN", {110: "10"}, {})
        position = _position(session, broker, "QTRAN", "100", _ago(100))
        _event(
            session,
            position,
            "sell",
            "40",
            today(),
            price=D(10),
            proceeds_to="cash",
            settle_on=_ago(-2),
        )
        session.commit()
        account = str(broker.id)
        body = admin_client.get(
            "/holdings/portfolio", params={"account": account, "period": "1y"}
        ).json()
        (line,) = body["accounts"][0]["lines"]
        assert D(line["market_value"]) == D(1000) and D(line["in_transit"]) == D(400)
        assert D(line["performance"]["basis"]) == D(600)
        assert D(line["performance"]["gain"]) == 0
        rows = _get(admin_client, account=account, period="1y", breakdown="holding")
        (holding, other) = rows["rows"]
        assert D(holding["end_value"]) == D(600) and D(other["end_value"]) == D(20400)
        assert D(rows["figures"]["end_value"]) == D(21000)

    def test_two_trades_on_one_ex_date(self, admin_client: TestClient, session: Session) -> None:
        """Bought 10 at 10.30 and sold 5 at 10.50, the close 10.40: 40.00 from
        the price, 20.00 from the dividend, 1.00 and 0.50 from the trades."""
        broker = self._broker(admin_client, session)
        self._closes(session, "QTWOT", {110: "10", 40: "10.40"}, {40: "0.20"})
        position = _position(session, broker, "QTWOT", "100", _ago(100))
        _event(session, position, "buy", "10", _ago(40), price=D("10.30"), funded_from="cash")
        _event(session, position, "sell", "5", _ago(40), price=D("10.50"), proceeds_to="cash")
        session.commit()
        own = self._own(admin_client, broker, "QTWOT")
        assert D(own["paid_out"]) == D(20)
        assert D(own["gain_on_it"]) == D("61.50")

    def test_an_ex_date_against_a_benchmark_and_by_asset_class(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """A flat benchmark given the same money trails by the dividend, and
        each asset class carries its part of what was paid out."""
        broker = self._broker(admin_client, session)
        self._closes(session, "QCMP", {110: "10"}, {40: "0.10"})
        _provider_closes(session, "QBENCH", 380)
        position = _position(session, broker, "QCMP", "300", _ago(100))
        _event(session, position, "set_quantity", "303", _ago(40))
        session.commit()
        resp = admin_client.put(
            "/investments/allocation/mix",
            json={"symbol": "QCMP", "mix": {"us_stocks": "60", "bonds": "40"}},
        )
        assert resp.status_code == 200, resp.text
        account = str(broker.id)
        own = _get(admin_client, account=account, symbol="QCMP", period="1y", benchmark="QBENCH")
        (bench,) = own["benchmarks"]
        assert D(bench["end_value"]) == D(3030) and D(bench["difference_value"]) == D(30)
        assert D(bench["difference_points"]) == D(own["holding"]["return"]["value"]) > 0
        body = _get(
            admin_client,
            account=account,
            period="1y",
            breakdown="asset_class",
            benchmark="QBENCH",
        )
        rows = {r["key"]: r for r in body["rows"]}
        for key, paid in (("us_stocks", "18"), ("bonds", "12")):
            assert D(rows[key]["paid_out"]) == D(rows[key]["gain"]) == D(paid)
            assert rows[key]["return"] == own["holding"]["return"]
            assert D(rows[key]["vs_benchmark_points"]) == D(bench["difference_points"])
        assert sum(D(r["gain"]) for r in body["rows"]) == D(body["figures"]["gain"])

    @pytest.mark.parametrize(
        ("trades", "figures", "benchmark_end", "rate"),
        [
            # 10 bought at 10.00 and sold at 15.00 in a day, then 1 kept:
            # 100.00 in and 150.00 out before the first day it is held.
            (
                [(40, "buy", "10", "10"), (40, "sell", "10", "15"), (10, "buy", "1", "10")],
                {"start_value": "10", "money_added": "-50", "gain": "50", "end_value": "10"},
                "-40",
                "0.00",
            ),
            # Held and sold out at 10.00, then a day trade that lost 1.00.
            (
                [
                    (40, "buy", "1", "10"),
                    (30, "sell", "1", "10"),
                    (10, "buy", "1", "10"),
                    (10, "sell", "1", "9"),
                ],
                {"start_value": "10", "money_added": "-9", "gain": "-1", "end_value": "0"},
                "1",
                "0.00",
            ),
            # First bought today, 1.00 under the close.
            (
                [(0, "buy", "1", "9")],
                {"start_value": "0", "money_added": "9", "gain": "1", "end_value": "10"},
                "9",
                None,
            ),
        ],
    )
    def test_the_page_counts_every_days_result_as_its_row_does(
        self,
        admin_client: TestClient,
        session: Session,
        trades: list[tuple[int, str, str, str]],
        figures: dict[str, str],
        benchmark_end: str,
        rate: str | None,
    ) -> None:
        """#1762: the result of a day outside the holding's own span is in
        its page's dollars, the comparison's too; the rate keeps the span."""
        broker = self._broker(admin_client, session)
        self._closes(session, "QDAY", {110: "10"}, {})
        _provider_closes(session, "QBENCH", 380)
        position = _position(session, broker, "QDAY", "0", _ago(100))
        for n, kind, shares, price in trades:
            cash = {"funded_from" if kind == "buy" else "proceeds_to": "cash"}
            _event(session, position, kind, shares, _ago(n), price=D(price), **cash)
        session.commit()
        own = self._own(admin_client, broker, "QDAY")  # agrees with its row
        assert D(own["gain_on_it"]) == D(figures["gain"])
        body = _get(
            admin_client, account=str(broker.id), symbol="QDAY", period="1y", benchmark="QBENCH"
        )
        assert {k: D(body["figures"][k]) for k in figures} == {k: D(v) for k, v in figures.items()}
        steps = {step["kind"]: D(step["amount"]) for step in body["steps"]}
        assert steps["added"] == D(figures["money_added"])
        assert steps["market"] == D(figures["gain"])
        # A flat benchmark given the same money: all of the gain is ahead.
        (bench,) = body["benchmarks"]
        assert (D(bench["end_value"]), D(bench["gain"])) == (D(benchmark_end), D(0))
        assert D(bench["difference_value"]) == D(figures["gain"])
        assert body["holding"]["return"]["value"] == rate

    def test_a_holding_held_before_the_period_opens_on_its_value(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """The ordinary case: 100 shares at 10.00 when the period opens, 10
        more bought at 12.00 in it, the close now 12.00. The page starts at
        1,000.00, adds 120.00 and gains 200.00, as the row does."""
        broker = self._broker(admin_client, session)
        self._closes(session, "QKEEP", {110: "10", 40: "12"}, {})
        position = _position(session, broker, "QKEEP", "100", _ago(100))
        _event(session, position, "buy", "10", _ago(20), price=D(12), funded_from="cash")
        session.commit()
        scope = {"account": str(broker.id), "period": "3m"}  # opens after the shares arrived
        own = _get(admin_client, symbol="QKEEP", **scope)
        body = _get(admin_client, breakdown="holding", **scope)
        (row,) = [r for r in body["rows"] if r["key"] == "QKEEP"]
        expected = {"start_value": 1000, "money_added": 120, "gain": 200, "end_value": 1320}
        for figures in (row, own["figures"]):
            assert {k: D(figures[k]) for k in expected} == expected
        assert D(own["figures"]["market_gain"]) == 200
        steps = {step["kind"]: D(step["amount"]) for step in own["steps"]}
        assert steps == {
            "start": 1000,
            "added": 120,
            "market": 200,
            "income": 0,
            "fees": 0,
            "end": 1320,
        }
        assert D(own["holding"]["gain_on_it"]) == 200
        assert D(own["holding"]["money_added"]) == 120

    def test_shares_priced_only_later_gain_what_their_row_says(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """10 shares arrive with no price; the first close, 30.00, comes
        later and is 33.00 now. Nothing was put in, on the page as in the
        row: the page does not take the first close for a purchase."""
        broker = self._broker(admin_client, session)
        _position(session, broker, "QLATE", "10", _ago(100))
        _close(session, "QLATE", "30", _ago(40))
        _close(session, "QLATE", "33", _ago(20))
        session.commit()
        own = self._own(admin_client, broker, "QLATE")
        assert (D(own["gain_on_it"]), D(own["money_added"])) == (330, 0)
        fig = _get(admin_client, account=str(broker.id), symbol="QLATE", period="1y")["figures"]
        assert (D(fig["start_value"]), D(fig["money_added"]), D(fig["gain"])) == (0, 0, 330)

    def test_a_sale_of_shares_that_never_had_a_close(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """With no close at all the shares were worth nothing here, but the
        sale's 500.00 still came out of the holding: its gain, not "Cash and
        other"'s."""
        broker = self._broker(admin_client, session)
        position = _position(session, broker, "QNOCL", "100", _ago(100))
        _event(session, position, "sell", "100", _ago(40), price=D(5), proceeds_to="cash")
        session.commit()
        body = _get(admin_client, account=str(broker.id), period="1y", breakdown="holding")
        (holding, other) = body["rows"]
        assert D(holding["money_added"]) == D(-500) and D(holding["gain"]) == D(500)
        assert holding["paid_out"] is None and D(other["gain"]) == 0

    def test_without_total_return_data_an_ex_date_is_unknown(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """No total-return data: what it paid out stays unknown and the gain
        the price's alone, shares moved or not."""
        broker = self._broker(admin_client, session)
        _close(session, "QNODA", "10", _ago(110))
        _close(session, "QNODA", "10.40", _ago(40))
        position = _position(session, broker, "QNODA", "100", _ago(100))
        _event(session, position, "set_quantity", "102", _ago(40))
        session.commit()
        own = self._own(admin_client, broker, "QNODA")
        assert own["paid_out"] is None
        assert D(own["gain_on_it"]) == D(40)

    def test_a_gap_in_the_data_on_an_event_day_is_unknown(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """The provider has no factor for the day the count changed: whether
        it paid a dividend that day is unknown, never zero."""
        broker = self._broker(admin_client, session)
        self._closes(session, "QGAPD", {110: "10"}, {})
        row = session.get(SecurityPrice, ("QGAPD", _ago(40), "tiingo"))
        assert row is not None
        row.total_return_factor = None
        position = _position(session, broker, "QGAPD", "300", _ago(100))
        _event(session, position, "set_quantity", "303", _ago(40))
        session.commit()
        own = self._own(admin_client, broker, "QGAPD")
        assert own["paid_out"] is None and D(own["gain_on_it"]) == 0

    def test_a_price_only_holding_is_its_price_alone(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """A plan fund with no ticker is price only: nothing is read as paid
        out on a day its shares move, sold out included."""
        broker = self._broker(admin_client, session)
        _close(session, "QPLAN", "10", _ago(110))
        _close(session, "QPLAN", "10.40", _ago(40))
        position = _position(session, broker, "QPLAN", "100", _ago(100))
        _event(session, position, "set_quantity", "102", _ago(40))
        _event(session, position, "sell", "102", _ago(20), price=D("10.40"), proceeds_to="cash")
        session.commit()
        held = inv.holding_series(
            session, [broker], _ago(105), today(), index_of=lambda _s: lambda _x: (None, True)
        )["QPLAN"]
        assert held.price_only and held.paid_out == 0
        assert held.gain == D(40)


class TestFeedHoldings:
    def _feed(self, session: Session, name: str = "Plan") -> uuid.UUID:
        plan = _account(session, name, manual=False)
        session.commit()
        return plan.id

    def _set(
        self, session: Session, account_id: uuid.UUID, n: int, symbol: str, q: str, value: str
    ) -> None:
        from purser.models import HoldingsSnapshot

        session.add(
            HoldingsSnapshot(
                account_id=account_id,
                as_of=_ago(n),
                symbol=symbol,
                quantity=D(q),
                market_value=D(value),
                source="feed",
            )
        )

    def test_a_lagging_feed_buy_is_shares_at_the_days_price(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """Review B1: thirty days of stale sets while the security rose
        0.2% a day, then 10 more shares: money added is the 10 shares at the
        day's price, not the market's move while the bank stood still."""
        _tiingo(admin_client)
        plan = self._feed(session)
        for n in range(40, 1, -1):
            self._set(session, plan, n, "QLAG", "100", "10000")
        self._set(session, plan, 1, "QLAG", "110", "11660")
        _provider_closes(session, "QLAG", 45, daily="1.002", close="100")
        session.commit()
        body = _get(admin_client, account=str(plan), period="1m", breakdown="holding")
        row = next(r for r in body["rows"] if r["key"] == "QLAG")
        assert D(row["money_added"]) == D("1060.0000")  # 10 x 106
        # The value's own change less the money added is 600; the gain also
        # counts what the return does as paid out, here the market's move the
        # bank's stale figures missed.
        assert D(row["paid_out"]) == D("-20.0000")
        assert D(row["gain"]) == D("580.0000")

    def test_a_feed_split_is_not_money_added(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _tiingo(admin_client)
        plan = self._feed(session)
        for n in range(20, 10, -1):
            self._set(session, plan, n, "QSPL", "10", "1000")
        for n in range(10, 0, -1):
            self._set(session, plan, n, "QSPL", "20", "1000")
        for n in range(25, 0, -1):
            session.add(
                SecurityPrice(
                    symbol="QSPL",
                    price_date=_ago(n),
                    source="tiingo",
                    close=D(100 if n > 10 else 50),
                    total_return_factor=None if n == 25 else D(1),
                )
            )
        session.commit()
        body = _get(admin_client, account=str(plan), period="1m", breakdown="holding")
        row = next(r for r in body["rows"] if r["key"] == "QSPL")
        assert D(row["money_added"]) == 0
        assert D(row["gain"]) == 0

    def test_a_split_the_bank_shows_before_the_close_is_stored(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """The bank's set shows the doubled count the morning of the split;
        the provider's split-day close arrives that evening, after the
        price job: the split is read from the bank's own figures."""
        _tiingo(admin_client)
        plan = self._feed(session)
        for n in range(20, 10, -1):
            self._set(session, plan, n, "QMIS", "10", "1000")
        for n in range(10, 0, -1):
            self._set(session, plan, n, "QMIS", "20", "1000")
        for n in range(25, 10, -1):  # no close yet from the split day on
            session.add(
                SecurityPrice(
                    symbol="QMIS",
                    price_date=_ago(n),
                    source="tiingo",
                    close=D(100),
                    total_return_factor=None if n == 25 else D(1),
                )
            )
        session.commit()
        body = _get(admin_client, account=str(plan), period="1m", breakdown="holding")
        row = next(r for r in body["rows"] if r["key"] == "QMIS")
        assert D(row["money_added"]) == 0
        assert D(row["gain"]) == 0

    def test_a_plan_fund_with_no_ticker_splits(
        self, admin_client: TestClient, session: Session
    ) -> None:
        plan = self._feed(session)
        name = "Stable Value Trust Q"
        for n in range(20, 10, -1):
            self._set(session, plan, n, name, "10", "1000")
        for n in range(10, 0, -1):
            self._set(session, plan, n, name, "20", "1000")
        session.commit()
        body = _get(admin_client, account=str(plan), period="1m", breakdown="holding")
        row = next(r for r in body["rows"] if r["key"] == name)
        assert D(row["money_added"]) == 0
        assert D(row["gain"]) == 0

    def test_a_holding_without_total_return_data_has_no_comparison(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _ledger(session)
        _tiingo(admin_client)
        _provider_closes(session, "QBENCH", 380)
        session.commit()
        body = _get(admin_client, period="1y", breakdown="holding", benchmark="QBENCH")
        row = next(r for r in body["rows"] if r["key"] == "QHOLD")
        assert row["vs_benchmark_points"] is None
        assert row["reason"] == perf.NO_TOTAL_RETURN


class TestRefusals:
    def test_a_breakdown_of_a_holding_is_refused(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _ledger(session)
        resp = admin_client.get(
            "/investments/performance", params={"symbol": "QHOLD", "breakdown": "account"}
        )
        assert resp.status_code == 422

    def test_an_unknown_account_is_not_found(
        self, admin_client: TestClient, session: Session
    ) -> None:
        resp = admin_client.get("/investments/performance", params={"account": str(uuid.uuid4())})
        assert resp.status_code == 404


class TestGroupsAndTaxTypes:
    def _kinds(self, session: Session, a: uuid.UUID, b: uuid.UUID) -> None:
        ledger.update_account(
            session, account_id=a, investment_kind="brokerage", actor_token_id=None
        )
        ledger.update_account(
            session, account_id=b, investment_kind="roth_ira", actor_token_id=None
        )
        session.commit()

    def test_a_group_and_a_tax_type_are_scopes(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, b = _ledger(session)
        self._kinds(session, a, b)
        retirement = _get(admin_client, group="retirement", period="1y")
        assert retirement["scope"]["kind"] == "group"
        assert retirement["scope"]["account_ids"] == [str(b)]
        taxable = _get(admin_client, tax_treatment="taxable", period="1y")
        assert taxable["scope"]["account_ids"] == [str(a)]
        resp = admin_client.get(
            "/investments/performance", params={"account": str(a), "group": "retirement"}
        )
        assert resp.status_code == 422

    def test_by_tax_type(self, admin_client: TestClient, session: Session) -> None:
        a, b = _ledger(session)
        self._kinds(session, a, b)
        body = _get(admin_client, period="1y", breakdown="tax_treatment")
        assert {r["key"] for r in body["rows"]} == {"taxable", "tax_free"}
        assert sum(D(r["end_value"]) for r in body["rows"]) == D(body["figures"]["end_value"])


class TestPortfolioColumns:
    def test_lines_and_holdings_carry_their_performance(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _ = _ledger(session)
        _tiingo(admin_client)
        _provider_closes(session, "QHOLD", 380)
        _provider_closes(session, "QBENCH", 380, daily="1.0002")
        session.commit()
        body = admin_client.get(
            "/holdings/portfolio",
            params={"period": "1y", "group_by": "holding", "benchmark": "QBENCH"},
        ).json()
        (account,) = [x for x in body["accounts"] if x["account_id"] == str(a)]
        (line,) = [x for x in account["lines"] if x["symbol"] == "QHOLD"]
        assert D(line["performance"]["gain"]) == 0
        assert D(line["performance"]["vs_benchmark_points"]) < 0
        (holding,) = [h for h in body["sections"][0]["holdings"] if h["symbol"] == "QHOLD"]
        assert holding["performance"]["return"]["value"] == line["performance"]["return"]["value"]
        assert D(line["performance"]["basis"]) == D(line["market_value"])
        # Bought 300 days ago: the 3,000 went into the holding in the year.
        assert D(line["performance"]["added"]) == D(3000)
        assert D(holding["performance"]["added"]) == D(3000)
        plain = admin_client.get("/holdings/portfolio").json()
        assert plain["accounts"][0]["lines"][0].get("performance") is None

    def test_as_of_values_from_the_set_then(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _b = _ledger(session)
        then = _ago(200)
        body = admin_client.get(
            "/holdings/portfolio", params={"as_of": then.isoformat(), "period": "3m"}
        ).json()
        assert body["as_of"] == then.isoformat()
        (account,) = [x for x in body["accounts"] if x["account_id"] == str(a)]
        # 5000 in, 300 shares bought at 10 a hundred days before: cash 2000.
        assert D(account["cash"]) == D(2000) and D(account["market_value"]) == D(3000)
        assert account["lines"][0]["performance"]["return"]["value"] is not None
        future = admin_client.get(
            "/holdings/portfolio", params={"as_of": (_ago(0) + timedelta(days=1)).isoformat()}
        )
        assert future.status_code == 422

    def test_the_benchmark_is_read_as_any_symbol_and_says_why_it_is_empty(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _ = _ledger(session)
        body = admin_client.get("/holdings/portfolio", params={"period": "1y"}).json()
        assert body["benchmark"] == {
            "symbol": "SPY",
            "as_of": None,
            "reason": "no_provider",
            "name": None,
        }
        _tiingo(admin_client)
        body = admin_client.get("/holdings/portfolio", params={"period": "1y"}).json()
        assert body["benchmark"] == {
            "symbol": "QBENCH",
            "as_of": None,
            "reason": "pending",
            "name": None,
        }
        _provider_closes(session, "QHOLD", 380)
        _provider_closes(session, "QBENCH", 380, daily="1.0002")
        session.commit()

        def line(benchmark: str) -> tuple[dict, dict]:  # type: ignore[type-arg]
            body = admin_client.get(
                "/holdings/portfolio", params={"period": "1y", "benchmark": benchmark}
            ).json()
            (account,) = [x for x in body["accounts"] if x["account_id"] == str(a)]
            return body["benchmark"], account["lines"][0]["performance"]

        upper, lower = line("QBENCH"), line(" qbench ")
        assert lower == upper
        assert lower[0] == {
            "symbol": "QBENCH",
            "as_of": _ago(1).isoformat(),
            "reason": None,
            "name": None,
        }
        assert D(lower[1]["vs_benchmark_points"]) < 0
        assert admin_client.get("/holdings/portfolio").json()["benchmark"] is None

    def test_a_holdings_gain_counts_what_it_paid_out(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """A dividend payer at a flat price: its gain is what it paid out to
        cash, as its return counts it, and the rows still add up."""
        a, _ = _ledger(session)
        _tiingo(admin_client)
        _provider_closes(session, "QHOLD", 380, daily="1.0001")
        _provider_closes(session, "QBENCH", 380)
        session.commit()
        body = admin_client.get(
            "/holdings/portfolio", params={"period": "1y", "group_by": "holding"}
        ).json()
        (account,) = [x for x in body["accounts"] if x["account_id"] == str(a)]
        (line,) = [x for x in account["lines"] if x["symbol"] == "QHOLD"]
        paid = D(line["performance"]["paid_out"])
        assert paid > 0 and D(line["performance"]["gain"]) == paid
        assert D(line["performance"]["return"]["value"]) > 0
        (holding,) = [h for h in body["sections"][0]["holdings"] if h["symbol"] == "QHOLD"]
        assert D(holding["performance"]["gain"]) == paid
        perf_body = _get(admin_client, period="1y", breakdown="holding")
        (row,) = [r for r in perf_body["rows"] if r["key"] == "QHOLD"]
        assert D(row["gain"]) == paid and D(row["paid_out"]) == paid
        assert sum(D(r["gain"]) for r in perf_body["rows"]) == D(perf_body["figures"]["gain"])

    def test_a_lines_reason_is_its_own_accounts(self) -> None:
        """A part without total-return data marks its own line, not another
        account's line of the same security."""
        from purser.investments import series as inv
        from purser.investments.performance import HoldingPerformance

        ok, missing = uuid.uuid4(), uuid.uuid4()
        held = inv.HoldingSeries(
            symbol="QHOLD",
            opening_value=D(200),
            end_value=D(200),
            flows=[],
            added=D(0),
            joined=D(0),
            paid_out=None,
            price_only=False,
            reason=perf.NO_TOTAL_RETURN,
            parts={
                ok: inv._Walked(
                    opening_value=D(100), end_value=D(100), changes=[(_ago(30), D(100))]
                ),
                missing: inv._Walked(
                    opening_value=D(100),
                    end_value=D(100),
                    reason=perf.NO_TOTAL_RETURN,
                    changes=[(_ago(30), D(100))],
                ),
            },
        )
        figures = HoldingPerformance.__new__(HoldingPerformance)
        figures.opening, figures.end = _ago(30), _ago(0)
        figures.held = {"QHOLD": held}
        figures.info = None
        mine = figures.line(ok, "QHOLD")
        assert mine is not None and mine.reason is None
        theirs = figures.line(missing, "QHOLD")
        assert theirs is not None and theirs.reason == perf.NO_TOTAL_RETURN
        both = figures.across("QHOLD", [ok, missing])
        assert both is not None and both.reason == perf.NO_TOTAL_RETURN

    def test_an_accounts_figures_are_its_breakdown_rows(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """Each account's Performance columns cover its holdings and its cash,
        and equal its row of the breakdown by account."""
        a, b = _ledger(session)
        _tiingo(admin_client)
        _provider_closes(session, "QHOLD", 380, daily="1.0001")
        _provider_closes(session, "QBENCH", 380, daily="1.0002")
        session.commit()
        body = admin_client.get(
            "/holdings/portfolio", params={"period": "1y", "benchmark": "QBENCH"}
        ).json()
        rows = {
            r["key"]: r
            for r in _get(admin_client, period="1y", breakdown="account", benchmark="QBENCH")[
                "rows"
            ]
        }
        assert {x["account_id"] for x in body["accounts"]} == {str(a), str(b)}
        for account in body["accounts"]:
            mine, row = account["performance"], rows[account["account_id"]]
            assert D(mine["gain"]) == D(row["gain"])
            assert mine["return"] == row["return"]
            assert mine["vs_benchmark_points"] == row["vs_benchmark_points"]
            assert D(mine["basis"]) == D(row["start_value"]) + D(row["money_added"]) + D(
                row["joined"]
            )
            assert D(mine["added"]) == D(row["money_added"])
        (first,) = [x for x in body["accounts"] if x["account_id"] == str(a)]
        assert D(first["performance"]["gain"]) == D(40)  # the dividend, in its cash
        plain = admin_client.get("/holdings/portfolio").json()
        assert plain["accounts"][0].get("performance") is None

    def test_as_of_lists_the_accounts_open_that_day(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """An account closed after the day is listed, open; one closed on or
        before it is not, nor one whose history starts after it."""
        a, b = _ledger(session)
        checking = _account(session, "Funding", "checking")
        _flat(session, checking, "income.salary", "9000", _ago(400))
        closing = _account(session, "Closing")
        _transfer(session, checking, closing, "700", _ago(300))
        _transfer(session, closing, checking, "700", _ago(100))
        session.commit()
        ledger.close_account(
            session,
            account_id=closing.id,
            adjustment_category=None,
            token=None,
            closed_on=_ago(100),
        )
        session.commit()

        def listed(day: date) -> dict[str, dict]:  # type: ignore[type-arg]
            resp = admin_client.get("/holdings/portfolio", params={"as_of": day.isoformat()})
            assert resp.status_code == 200, resp.text
            return {x["account_id"]: x for x in resp.json()["accounts"]}

        then = listed(_ago(200))
        assert set(then) == {str(a), str(closing.id)}
        assert then[str(closing.id)]["closed"] is False
        assert D(then[str(closing.id)]["cash"]) == D(700)
        assert set(listed(_ago(100))) == {str(a)}
        assert set(listed(_ago(10))) == {str(a), str(b)}
        assert set(listed(_ago(0))) == {str(a), str(b)}


class TestBalanceCard:
    """A brokerage account's Balance card (#1344 D2, decision 332): its one
    chart read carries the dashed "Starting value plus money added" line and
    the gap at today, the same figures as the account's performance read
    over the window drawn."""

    def test_the_dashed_line_and_the_gain_on_a_brokerage_account(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _ = _ledger(session)
        resp = admin_client.get(f"/accounts/{a}/charts/balance", params={"history": "1y"})
        assert resp.status_code == 200, resp.text
        chart = resp.json()
        points = chart["points"]
        first = date.fromisoformat(points[0]["date"])
        perf_read = _get(
            admin_client,
            account=str(a),
            start=(first + timedelta(days=1)).isoformat(),
            chart="true",
        )
        # The dashed line opens at the window's first value and adds what
        # was put in: here the transfer 100 days ago.
        assert D(points[0]["put_in"]) == D(points[0]["value"]) == D(5000)
        assert D(points[-1]["put_in"]) == D(6000)
        assert D(chart["tiles"]["gain"]) == D(perf_read["figures"]["gain"]) == D(40)
        assert all(D(p["gain"]) == D(p["value"]) - D(p["put_in"]) for p in points)
        by_day = {p["date"]: D(p["put_in"]) for p in perf_read["series"]}
        for p in points:
            if p["date"] in by_day:
                assert D(p["put_in"]) == by_day[p["date"]]

    def test_with_a_forecast_only_the_history_carries_it(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _ = _ledger(session)
        chart = admin_client.get(
            f"/accounts/{a}/charts/balance", params={"history": "3m", "forecast": 30}
        ).json()
        assert all(p["put_in"] is not None for p in chart["points"] if not p["forecast"])
        assert all(p["put_in"] is None for p in chart["points"] if p["forecast"])
        # Today's point (the forecast's opening) and the tile share one base.
        (at_today,) = [
            p for p in chart["points"] if p["date"] == today().isoformat() and not p["forecast"]
        ]
        assert D(at_today["gain"]) == D(chart["tiles"]["gain"])

    def test_another_account_has_none(self, admin_client: TestClient, session: Session) -> None:
        _ledger(session)
        checking = admin_client.get("/accounts").json()
        (row,) = [x for x in checking if x["name"] == "Checking"]
        chart = admin_client.get(f"/accounts/{row['id']}/charts/balance").json()
        assert all(p["put_in"] is None for p in chart["points"])
        assert chart["tiles"]["gain"] is None
