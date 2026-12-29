"""A payment pending on both accounts is in each account's forecast once.

A scheduled card payment pending at both banks is two bank transactions and
one suggested match, which names one of them. The forecast of the other
account subtracted the planned payment again, although its own pending
transaction was in its balance (#1681, decision 478).

Synthetic data only; dates from the pinned clock (#533); money is Decimal
strings (guardrail 1).
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from itertools import permutations

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

from purser import audit, digest, matching, suggestions
from purser.core.matching import surely_paired
from purser.db import get_sessionmaker
from purser.ledger import resolve_account
from purser.models import Suggestion, Transaction
from tests.conftest import ADMIN_SETUP, reset_db, today
from tests.test_hand_entry_settlement import _connect
from tests.test_matching import _imported
from tests.test_transfer_pair_suggestions import (
    CARD,
    CHECKING,
    SAVINGS,
    seeded,  # noqa: F401
)

LOW, HIGH = uuid.UUID(int=1), uuid.UUID(int=2**128 - 1)
CARD_B = "liabilities.card_b"
HOLIDAY = "assets.holiday"
NAMES = {CARD: "REWARDS", SAVINGS: "RESERVE", CARD_B: "TRAVEL"}
# Both before the pass, with either one winning a tie on ids, or one a pass
# ahead of the other.
ORDERS = ["paying_high", "receiving_high", "paying_first", "receiving_first"]
# The paying account's text names no account, so at another amount than the
# planned one only the other account's transaction can be suggested.
SILENT = "EXAMPLE AUTOPAY"


@pytest.fixture
def fed(seeded: dict[str, str]) -> None:  # noqa: F811
    _connect(CHECKING, CARD, SAVINGS)


def _occurrence(
    client: TestClient,
    to: str = CARD,
    *,
    kept_on: str = CHECKING,
    amount: str = "100.00",
    estimated: bool = False,
    enter: bool = False,
) -> str:
    """Today's planned transfer from checking to ``to``, by a schedule kept on
    either account."""
    response = client.post(
        "/schedules",
        json={
            "name": f"Example payment {to}",
            "account": kept_on,
            "counterparty_account": to if kept_on == CHECKING else CHECKING,
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "amount": f"-{amount}" if kept_on == CHECKING else amount,
            "amount_type": "estimated" if estimated else "fixed",
            "autopost_policy": "wait_for_match",
        },
    )
    assert response.status_code == 201, response.text
    schedule = client.get(f"/schedules/{response.json()['id']}").json()
    entry = str(schedule["instances"][0]["transaction_id"])
    if enter:
        entered = client.post(f"/expected/{entry}/enter")
        assert entered.status_code == 200, entered.text
    return entry


def _bank(
    client: TestClient,
    engine: Engine,
    path: str,
    amount: str = "100.00",
    *,
    payee: str | None = None,
    status: str = "pending",
    days: int = 0,
    transaction_id: uuid.UUID | None = None,
) -> str:
    return _imported(
        client,
        engine,
        path,
        f"-{amount}" if path == CHECKING else amount,
        today() + timedelta(days=days),
        payee=payee or ("PAYMENT TO REWARDS" if path == CHECKING else "PAYMENT FROM EVERYDAY"),
        status=status,
        content_hash=f"hash-{uuid.uuid4()}",
        transaction_id=transaction_id,
    )


def _run() -> None:
    with get_sessionmaker().begin() as session:
        matching.run_matching(session)


def _both_sides(
    client: TestClient,
    engine: Engine,
    order: str,
    *,
    amount: str = "100.00",
    payee: str | None = None,
    status: str = "pending",
) -> None:
    paying_id, receiving_id = (HIGH, LOW) if order == "paying_high" else (LOW, HIGH)
    sides = [(CHECKING, payee, paying_id), (CARD, None, receiving_id)]
    if order == "receiving_first":
        sides.reverse()
    for path, words, row_id in sides:
        _bank(client, engine, path, amount, payee=words, status=status, transaction_id=row_id)
        if order.endswith("first"):
            _run()
    _run()


def _proposed_on(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT a.path::text FROM matches m"
                    " JOIN postings p ON p.transaction_id = m.posted_id"
                    " JOIN accounts a ON a.id = p.account_id AND NOT a.is_virtual"
                    " WHERE m.state = 'proposed' ORDER BY 1"
                )
            ).scalars()
        )


def _ends_at(client: TestClient, account: str) -> Decimal:
    response = client.get("/forecast", params={"account": account, "days": 5})
    assert response.status_code == 200, response.text
    return Decimal(response.json()["days"][-1]["balance"])


def _ends(client: TestClient, other: str = CARD) -> tuple[Decimal, Decimal]:
    return _ends_at(client, CHECKING), _ends_at(client, other)


def _categorize(client: TestClient, row: str) -> None:
    """A category a person chose."""
    moved = client.patch(f"/transactions/{row}", json={"category": "expenses.utilities"})
    assert moved.status_code == 200, moved.text


def _file(row: str, source: str) -> None:
    """A category automation gave the pending ``row``, with the record it
    leaves."""
    with get_sessionmaker().begin() as session:
        tx = session.get_one(Transaction, uuid.UUID(row))
        category = resolve_account(session, "expenses.utilities")
        leg = next(p for p in tx.postings if p.account.is_virtual)
        leg.account_id = category.id
        audit.record(
            session,
            actor_token_id=None,
            action="transaction.categorize",
            entity_type="transaction",
            entity_id=tx.id,
            after={"category": category.path, "source": source},
        )


def _reject(entry: str, row: str) -> None:
    """The memory a person's rejection of ``row`` for ``entry`` leaves."""
    with get_sessionmaker().begin() as session:
        expected = session.get_one(Transaction, uuid.UUID(entry))
        session.add(
            Suggestion(
                kind=suggestions.KIND_MATCH,
                status=suggestions.STATUS_REJECTED,
                fingerprint=f"{suggestions._match_slot_prefix(expected)}{row}",
                draft={},
                evidence={},
                source="detected",
            )
        )


def _own_debit(engine: Engine) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text(
                    "SELECT t.id FROM transactions t JOIN postings p ON p.transaction_id = t.id"
                    " JOIN accounts a ON a.id = p.account_id"
                    " WHERE t.origin = 'import' AND a.path = 'assets.checking'"
                )
            ).scalar_one()
        )


def _manual(
    client: TestClient,
    status: str = "posted",
    *,
    account: str = CHECKING,
    amount: str = "-100.00",
) -> None:
    """Money a person entered, out of checking unless said otherwise."""
    created = client.post(
        "/transactions",
        json={
            "account": account,
            "amount": amount,
            "date": str(today()),
            "status": status,
            "category": "expenses.utilities",
        },
    )
    assert created.status_code == 201, created.text


def _bills() -> list[str]:
    with get_sessionmaker()() as session:
        return [item["transaction_id"] for item in digest._upcoming(session, today())["items"]]


@pytest.mark.usefixtures("fed")
class TestBothSidesPending:
    @pytest.mark.parametrize("mode", ["when_certain", "recommend"])
    @pytest.mark.parametrize("kept_on", [CHECKING, CARD])
    @pytest.mark.parametrize("order", ORDERS)
    def test_each_account_counts_the_payment_once(
        self, client: TestClient, migrated_engine: Engine, order: str, kept_on: str, mode: str
    ) -> None:
        assert client.put("/config", json={"auto_match": mode}).status_code == 200
        entry = _occurrence(client, kept_on=kept_on)
        assert _ends(client) == (Decimal(-100), Decimal(100))
        assert (entry in _bills()) == (kept_on == CHECKING)
        _both_sides(client, migrated_engine, order)
        assert len(_proposed_on(migrated_engine)) == 1
        assert _ends(client) == (Decimal(-100), Decimal(100))
        assert _bills() == []

    @pytest.mark.parametrize("kept_on", [CHECKING, CARD])
    @pytest.mark.parametrize("order", ORDERS)
    def test_an_estimate_when_the_paying_bank_names_no_card(
        self, client: TestClient, migrated_engine: Engine, order: str, kept_on: str
    ) -> None:
        """Only the card's transaction can be suggested, and the bank's amount
        counts on both accounts."""
        _occurrence(client, kept_on=kept_on, estimated=True)
        _both_sides(client, migrated_engine, order, amount="110.00", payee=SILENT)
        assert _proposed_on(migrated_engine) == [CARD]
        assert _ends(client) == (Decimal(-110), Decimal(110))
        assert _bills() == []

    @pytest.mark.parametrize("order", ORDERS)
    def test_an_entered_occurrence(
        self, client: TestClient, migrated_engine: Engine, order: str
    ) -> None:
        """Entered, both of its sides are in the balances until the match is
        confirmed: the forecast takes each out where its bank transaction is."""
        _occurrence(client, enter=True)
        _both_sides(client, migrated_engine, order, amount="110.00")
        assert len(_proposed_on(migrated_engine)) == 1
        assert _ends(client) == (Decimal(-110), Decimal(110))

    def test_the_coverage_says_so(self, client: TestClient, migrated_engine: Engine) -> None:
        _occurrence(client)
        _both_sides(client, migrated_engine, "receiving_first")
        for account, net in ((CHECKING, "-100"), (CARD, "100")):
            coverage = client.get("/forecast", params={"account": account}).json()["coverage"]
            assert coverage["matches_pending"] == 1
            assert Decimal(coverage["matches_pending_net"]) == Decimal(net)

    def test_two_payments_of_one_amount(self, client: TestClient, migrated_engine: Engine) -> None:
        """Which of the paying account's two transactions belongs to which
        payment is open; that each payment has one is not."""
        _occurrence(client, CARD)
        _occurrence(client, SAVINGS)
        for path in (CARD, SAVINGS):
            _bank(client, migrated_engine, path)
        _run()
        assert _proposed_on(migrated_engine) == [SAVINGS, CARD]
        for _ in range(2):
            _bank(client, migrated_engine, CHECKING, payee=SILENT)
        _run()
        assert _ends_at(client, CHECKING) == Decimal(-200)
        assert _ends_at(client, CARD) == Decimal(100)
        assert _ends_at(client, SAVINGS) == Decimal(100)

    def test_a_category_on_the_suggested_transaction(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        """A category a person chose on the suggested transaction replaces the
        row that carries it; the suggestion still stands for the payment."""
        _occurrence(client)
        card_row = _bank(client, migrated_engine, CARD, status="posted", payee="WEB CREDIT")
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        _run()
        assert _proposed_on(migrated_engine) == [CARD]
        _bank(client, migrated_engine, CHECKING, status="posted", payee=SILENT)
        _categorize(client, card_row)
        assert _ends(client) == (Decimal(-100), Decimal(100))

    @pytest.mark.parametrize("field", ["payee", "memo", "date"])
    def test_an_edit_that_says_nothing_about_a_category(
        self, client: TestClient, migrated_engine: Engine, field: str
    ) -> None:
        """A posted debit whose payee, memo or date a person corrects is still
        the payment."""
        _occurrence(client)
        _bank(client, migrated_engine, CARD)
        _run()
        own = _bank(client, migrated_engine, CHECKING, payee=SILENT, status="posted")
        said = str(today() - timedelta(days=1)) if field == "date" else "Example Card Company"
        edited = client.patch(f"/transactions/{own}", json={field: said})
        assert edited.status_code == 200, edited.text
        assert _ends(client) == (Decimal(-100), Decimal(100))

    def test_a_category_payee_history_guessed(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Payee history and the AI file nearly every transaction, and only
        guess (decision 401): the payment is still the payment."""
        _occurrence(client)
        _both_sides(client, migrated_engine, "receiving_first")
        own = _own_debit(migrated_engine)
        _file(own, "deterministic")
        assert _ends(client) == (Decimal(-100), Decimal(100))


@pytest.mark.usefixtures("fed")
class TestTheOwnSideHasNotCome:
    """The plan is still to come on that account, so it still counts."""

    @pytest.mark.parametrize("kept_on", [CHECKING, CARD])
    @pytest.mark.parametrize("side", [CHECKING, CARD])
    def test_only_the_other_account_has_its_transaction(
        self, client: TestClient, migrated_engine: Engine, side: str, kept_on: str
    ) -> None:
        entry = _occurrence(client, kept_on=kept_on)
        _bank(client, migrated_engine, side)
        _run()
        assert _proposed_on(migrated_engine) == [side]
        assert _ends(client) == (Decimal(-100), Decimal(100))
        assert (entry in _bills()) == (kept_on == CHECKING != side)

    @pytest.mark.parametrize(
        ("amount", "days"), [("99.99", 0), ("100.00", -6)], ids=["amount", "date"]
    )
    def test_a_transaction_that_does_not_fit_the_payment(
        self, client: TestClient, migrated_engine: Engine, amount: str, days: int
    ) -> None:
        _occurrence(client)
        _bank(client, migrated_engine, CARD)
        _run()
        _bank(client, migrated_engine, CHECKING, amount, days=days, payee=SILENT)
        assert _proposed_on(migrated_engine) == [CARD]
        assert _ends_at(client, CHECKING) == -100 - Decimal(amount)

    def test_one_transaction_for_two_payments(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Which payment it belongs to is not decided, so neither plan is
        left out."""
        _occurrence(client, CARD)
        _occurrence(client, SAVINGS)
        for path in (CARD, SAVINGS):
            _bank(client, migrated_engine, path)
        _run()
        _bank(client, migrated_engine, CHECKING, payee=SILENT)
        assert _proposed_on(migrated_engine) == [SAVINGS, CARD]
        assert _ends_at(client, CHECKING) == Decimal(-300)

    def test_another_transfer_that_fits_it_as_well(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        """The paying account's transaction can be the unscheduled transfer
        to savings."""
        _occurrence(client)
        _bank(client, migrated_engine, CARD)
        _run()
        _bank(client, migrated_engine, SAVINGS)
        _bank(client, migrated_engine, CHECKING, payee=SILENT)
        assert _ends_at(client, CHECKING) == Decimal(-200)

    def test_a_transaction_proposed_for_another_entry(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        """It settles that bill; it cannot be this payment too."""
        _occurrence(client)
        _bank(client, migrated_engine, CARD)
        _run()
        bill = client.post(
            "/schedules",
            json={
                "name": "Example bill",
                "account": CHECKING,
                "payee": SILENT,
                "category": "expenses.utilities",
                "rrule": "FREQ=MONTHLY",
                "dtstart": today().isoformat(),
                "amount": "-100.00",
                "amount_type": "fixed",
                "autopost_policy": "wait_for_match",
            },
        )
        assert bill.status_code == 201, bill.text
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        _bank(client, migrated_engine, CHECKING, payee=SILENT)
        _run()
        assert _proposed_on(migrated_engine) == [CHECKING, CARD]
        assert _ends_at(client, CHECKING) == Decimal(-200)

    def test_a_transaction_a_person_said_is_not_it(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        _occurrence(client)
        _both_sides(client, migrated_engine, "paying_high")
        assert _proposed_on(migrated_engine) == [CHECKING]
        (match,) = client.get("/matching/proposed").json()
        assert client.post(f"/matching/{match['id']}/reject").status_code == 200
        _run()
        assert _proposed_on(migrated_engine) == [CARD]
        assert _ends(client) == (Decimal(-200), Decimal(100))

    @pytest.mark.parametrize("status", ["pending", "posted"])
    def test_a_manual_transaction_is_not_the_banks(
        self, client: TestClient, migrated_engine: Engine, status: str
    ) -> None:
        """What a person entered beside their schedule stays theirs."""
        _occurrence(client)
        _bank(client, migrated_engine, CARD)
        _run()
        _manual(client, status)
        assert _ends_at(client, CHECKING) == Decimal(-200)

    @pytest.mark.parametrize("by", ["person", "rule"])
    @pytest.mark.parametrize("mode", ["when_certain", "recommend"])
    @pytest.mark.parametrize("status", ["pending", "posted"])
    def test_a_transaction_filed_under_a_category_is_what_it_says(
        self, client: TestClient, migrated_engine: Engine, status: str, mode: str, by: str
    ) -> None:
        """Uncategorized, a debit of exactly the amount is taken for the
        payment, as the link pass takes it. Its category says it is not."""
        assert client.put("/config", json={"auto_match": mode}).status_code == 200
        _occurrence(client)
        _bank(client, migrated_engine, CARD)
        _run()
        grocery = _bank(client, migrated_engine, CHECKING, payee="CORNER GROCERY")
        assert _ends_at(client, CHECKING) == Decimal(-100)
        if by == "person":
            _categorize(client, grocery)
        else:
            _file(grocery, "rule")
        if status == "posted":
            posted = client.post(f"/transactions/{grocery}/post")
            assert posted.status_code == 200, posted.text
        assert _ends(client) == (Decimal(-200), Decimal(100))

    def test_a_pair_a_person_said_is_no_transfer(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        _occurrence(client)
        card_row = _bank(client, migrated_engine, CARD)
        _run()
        own = _bank(client, migrated_engine, CHECKING, payee="CORNER GROCERY")
        assert _ends_at(client, CHECKING) == Decimal(-100)
        rejected = client.post(
            "/matching/transfer-candidates/reject",
            json={"outgoing_id": own, "incoming_id": card_row},
        )
        assert rejected.status_code == 200, rejected.text
        assert _ends(client) == (Decimal(-200), Decimal(100))

    @pytest.mark.parametrize("status", ["pending", "posted"])
    @pytest.mark.parametrize("credit", ["none", "deterministic", "rule", "person", "manual"])
    def test_a_debit_that_may_be_a_transfer_elsewhere(
        self, client: TestClient, migrated_engine: Engine, credit: str, status: str
    ) -> None:
        """Checking's only debit went to savings, where 100.00 came in. What
        that credit is filed as, or who entered it, does not make the debit
        the card payment's."""
        _occurrence(client)
        _bank(client, migrated_engine, CARD)
        _run()
        rows = [_bank(client, migrated_engine, CHECKING, payee="TRANSFER TO RESERVE")]
        assert _ends_at(client, CHECKING) == Decimal(-100)
        if credit == "manual":
            _manual(client, status, account=SAVINGS, amount="100.00")
        else:
            rows.append(_bank(client, migrated_engine, SAVINGS))
            if credit == "person":
                _categorize(client, rows[1])
            elif credit != "none":
                _file(rows[1], credit)
        if status == "posted":
            for row in rows:
                posted = client.post(f"/transactions/{row}/post")
                assert posted.status_code == 200, posted.text
        assert _ends(client) == (Decimal(-200), Decimal(100))

    @pytest.mark.parametrize("credit", ["none", "person"])
    def test_a_rejected_debit_does_not_explain_the_credit_elsewhere(
        self, client: TestClient, migrated_engine: Engine, credit: str
    ) -> None:
        """Two debits, one rejected for the payment, and 100.00 on savings:
        the other debit may still be the one that went there."""
        entry = _occurrence(client)
        _bank(client, migrated_engine, CARD)
        _run()
        _reject(entry, _bank(client, migrated_engine, CHECKING, payee=SILENT))
        _bank(client, migrated_engine, CHECKING, payee="TRANSFER TO RESERVE")
        assert _ends_at(client, CHECKING) == Decimal(-200)
        savings = _bank(client, migrated_engine, SAVINGS)
        if credit == "person":
            _categorize(client, savings)
        assert _ends(client) == (Decimal(-300), Decimal(100))


@pytest.mark.usefixtures("fed")
class TestNothingStandsInForAMissingTransaction:
    """Payments of one amount whose receiving sides are all here. A
    transaction that cannot be a payment's own frees no other for it: what
    is left out never exceeds what the bank sent."""

    @pytest.mark.parametrize("stand_in", ["manual", "person", "rule"])
    @pytest.mark.parametrize("debits", [0, 1, 2, 3])
    @pytest.mark.parametrize("payments", [2, 3])
    def test_every_count_of_debits(
        self,
        client: TestClient,
        migrated_engine: Engine,
        payments: int,
        debits: int,
        stand_in: str,
    ) -> None:
        """With a debit for every payment every plan is left out. With fewer,
        which payment is still to come is not known, so every plan stays."""
        targets = [CARD, SAVINGS, CARD][:payments]
        for to in targets:
            _occurrence(client, to)
        for to in targets:
            _bank(client, migrated_engine, to)
        _run()
        assert CHECKING not in _proposed_on(migrated_engine)
        for _ in range(debits):
            _bank(client, migrated_engine, CHECKING, payee=SILENT)
        if stand_in == "manual":
            _manual(client)
        else:
            row = _bank(client, migrated_engine, CHECKING, payee="CORNER GROCERY")
            if stand_in == "person":
                _categorize(client, row)
            else:
                _file(row, "rule")
        planned = 0 if debits >= payments else payments
        assert _ends_at(client, CHECKING) == -100 * (debits + 1 + planned)
        assert len(_bills()) == planned

    def test_one_debit_rejected_for_both(self, client: TestClient, migrated_engine: Engine) -> None:
        entries = [_occurrence(client, to) for to in (CARD, SAVINGS)]
        for to in (CARD, SAVINGS):
            _bank(client, migrated_engine, to)
        _run()
        assert _proposed_on(migrated_engine) == [SAVINGS, CARD]
        rejected = _bank(client, migrated_engine, CHECKING, payee=SILENT)
        _bank(client, migrated_engine, CHECKING, payee=SILENT)
        assert _ends_at(client, CHECKING) == Decimal(-200)
        for entry in entries:
            _reject(entry, rejected)
        assert _ends_at(client, CHECKING) == Decimal(-400)
        assert len(_bills()) == 2


def test_a_planned_transfer_no_schedule_made(
    client: TestClient, migrated_engine: Engine, fed: None
) -> None:
    """A one-off transfer still open: the same rule, on both accounts."""
    entry = _occurrence(client)
    with migrated_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE transactions SET schedule_id = NULL, occurrence_date = NULL,"
                " origin = 'human' WHERE id = :t"
            ),
            {"t": entry},
        )
        conn.execute(text("UPDATE schedules SET status = 'paused'"))
    card_row = _bank(client, migrated_engine, CARD)
    _bank(client, migrated_engine, CHECKING)
    with migrated_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO matches (expected_id, posted_id, score, variance, state)"
                " VALUES (:e, :p, 0.9, 0, 'proposed')"
            ),
            {"e": entry, "p": card_row},
        )
    assert _ends(client) == (Decimal(-100), Decimal(100))
    with get_sessionmaker()() as session:
        for path in (CHECKING, CARD):
            account = resolve_account(session, path)
            assert matching.proposed_settlements(
                session, account_id=account.id, expected_ids=[uuid.UUID(entry)]
            ) == {uuid.UUID(entry)}


@dataclass(frozen=True)
class Payment:
    paid: str
    kept_here: bool
    silent: bool
    days: tuple[int, int]
    left: bool  # the paying account's transaction has come


PAYMENTS = st.builds(
    Payment,
    paid=st.sampled_from(["100.00", "110.00"]),
    kept_here=st.booleans(),
    silent=st.booleans(),
    days=st.tuples(st.integers(0, 2), st.integers(0, 2)),
    left=st.sampled_from([True, True, False]),
)
# Money out of checking that is no payment, by what says so.
STRAYS = st.tuples(
    st.sampled_from(["manual", "person", "rule", "rejected"]), st.sampled_from(["100.00", "110.00"])
)
# Transfers from checking to an account no payment goes to, both sides here: by
# what the credit there says of itself.
ELSEWHERE = st.tuples(
    st.sampled_from(["none", "deterministic", "rule", "person", "manual"]),
    st.sampled_from(["100.00", "110.00"]),
)


@settings(
    max_examples=50, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    payments=st.lists(PAYMENTS, min_size=1, max_size=3),
    strays=st.lists(STRAYS, max_size=3),
    elsewhere=st.lists(ELSEWHERE, max_size=2),
    order=st.permutations(range(6)),
    passes_between=st.booleans(),
    mode=st.sampled_from(["when_certain", "recommend"]),
)
@example(
    payments=[Payment("100.00", True, True, (0, 0), left=False)],
    strays=[],
    elsewhere=[("rule", "100.00")],
    order=list(range(6)),
    passes_between=False,
    mode="when_certain",
)
def test_generated_payments_count_once(
    client: TestClient,
    migrated_engine: Engine,
    payments: list[Payment],
    strays: list[tuple[str, str]],
    elsewhere: list[tuple[str, str]],
    order: list[int],
    passes_between: bool,
    mode: str,
) -> None:
    """One to three payments from checking, each to its own account, of equal
    or different amounts, their transactions arriving in any order, beside
    other money of the same amounts: debits that are no payment, and
    transfers to an account no payment goes to.

    What is checked comes from what was generated, never from which rows
    would fit. Checking ends at every debit the bank sent, plus the plan of
    every payment whose own debit was held back. With one held back the
    forecast may show less, never more, also when another transfer's debit
    is there to be mistaken for it. With every debit here each payment
    counts exactly once, on both of its accounts."""
    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code in (200, 201)
    targets = [CARD, SAVINGS, CARD_B][: len(payments)]
    for path, name, type_ in (
        (CHECKING, "Everyday", "checking"),
        (CARD, "Rewards", "credit_card"),
        (SAVINGS, "Reserve", "savings"),
        (CARD_B, "Travel", "credit_card"),
        (HOLIDAY, "Holiday", "savings"),
    ):
        made = client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert made.status_code == 201, made.text
    made = client.post(
        "/categories",
        json={"name": "Utilities", "type": "category_expense", "path": "expenses.utilities"},
    )
    assert made.status_code == 201, made.text
    _connect(CHECKING, HOLIDAY, *targets)
    assert client.put("/config", json={"auto_match": mode}).status_code == 200
    entries = [
        _occurrence(client, to, kept_on=CHECKING if payment.kept_here else to, estimated=True)
        for payment, to in zip(payments, targets, strict=True)
    ]
    for index in order:
        which, receiving = divmod(index, 2)
        if which >= len(payments) or not (receiving or payments[which].left):
            continue
        payment, to = payments[which], targets[which]
        words = SILENT if payment.silent else f"PAYMENT TO {NAMES[to]}"
        _bank(
            client,
            migrated_engine,
            to if receiving else CHECKING,
            payment.paid,
            payee="PAYMENT FROM EVERYDAY" if receiving else words,
            days=payment.days[receiving],
        )
        if passes_between:
            _run()
    _run()
    assert len(_proposed_on(migrated_engine)) == len(payments)
    for why, amount in strays:
        if why == "manual":
            _manual(client, amount=f"-{amount}")
            continue
        row = _bank(client, migrated_engine, CHECKING, amount, payee="CORNER GROCERY")
        if why == "person":
            _categorize(client, row)
        elif why == "rule":
            _file(row, "rule")
        else:
            for entry in entries:
                _reject(entry, row)
    for says, amount in elsewhere:
        _bank(client, migrated_engine, CHECKING, amount, payee=SILENT)
        if says == "manual":
            _manual(client, account=HOLIDAY, amount=amount)
            continue
        row = _bank(client, migrated_engine, HOLIDAY, amount)
        if says == "person":
            _categorize(client, row)
        elif says != "none":
            _file(row, says)
    right = -sum(Decimal(p.paid) if p.left else Decimal(100) for p in payments)
    right -= sum(Decimal(amount) for _, amount in [*strays, *elsewhere])
    ends = _ends_at(client, CHECKING)
    if all(p.left for p in payments):
        assert ends == right
    else:
        assert ends <= right
    if all(p.left for p in payments) and all(why != "rejected" for why, _ in strays):
        for payment, to in zip(payments, targets, strict=True):
            assert _ends_at(client, to) == Decimal(payment.paid)


NODES = st.tuples(st.sampled_from(range(4)), st.sampled_from(range(10, 14)))


@settings(max_examples=500, deadline=None)
@given(pairs=st.sets(NODES, max_size=12))
def test_surely_paired_is_every_largest_pairing(pairs: set[tuple[int, int]]) -> None:
    """Checked against every way to pair four rows with four."""
    pairings = [
        {(out, inc) for out, inc in zip(range(4), chosen, strict=True)} & pairs
        for chosen in permutations(range(10, 14))
    ]
    most = max(len(p) for p in pairings)
    largest = [{row for pair in p for row in pair} for p in pairings if len(p) == most]
    assert surely_paired(sorted(pairs)) == set.intersection(*largest)
