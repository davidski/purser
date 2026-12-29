"""What a manual transaction matches does not depend on the order in which the
pass decides, nor on how many passes run (issue #1638, DESIGN 5.4 and 5.6).

Synthetic data only; dates come from the pinned clock (#533).
"""

import itertools
import uuid
from datetime import timedelta
from decimal import Decimal

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine

from purser import appsettings, ledger, matching
from purser.core import ledger as core
from purser.models import Transaction
from tests.conftest import reset_db, today
from tests.test_matching_concurrency import BILLS, CHECKING, Bills
from tests.test_two_bills_one_row import _bank, _bill, _end_state, _session

AMOUNT = "-21.00"
SHOP, WATER = "SQ *0042 PURCHASE", "Example Water"
# Days from today, past the entry match window of each other.
ENTRIES = st.lists(st.integers(-6, 3), min_size=1, max_size=3)
ROWS = st.lists(
    st.tuples(st.integers(-9, 0), st.sampled_from([SHOP, WATER])), min_size=1, max_size=3
)


def _typed(days: int) -> uuid.UUID:
    with _session() as session:
        tx = ledger.create_flat_transaction(
            session,
            account_ref=CHECKING,
            category_ref=BILLS,
            amount=Decimal(AMOUNT),
            date=today() + timedelta(days=days),
            payee_name="Corner Cafe",
            requested_status=core.Status.EXPECTED,
            origin=core.Origin.HUMAN,
            token=None,
        )
        session.commit()
        return tx.id


def _build(
    engine: Engine, entries: list[int], rows: list[tuple[int, str]], bill: bool
) -> tuple[list[uuid.UUID], list[uuid.UUID], list[uuid.UUID]]:
    reset_db(engine)
    Bills()
    return (
        [_typed(days) for days in entries],
        [_bill(AMOUNT, WATER)] if bill else [],
        [_bank(AMOUNT, text, days) for days, text in rows],
    )


def _confirmed(live: set[tuple[uuid.UUID, uuid.UUID, str]]) -> set[tuple[uuid.UUID, uuid.UUID]]:
    return {(entry, row) for entry, row, state in live if state == "confirmed"}


@settings(
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(entries=ENTRIES, rows=ROWS, bill=st.booleans())
@example(entries=[-2, 1], rows=[(-5, SHOP), (-4, WATER)], bill=False)
@example(entries=[-5], rows=[(-7, SHOP), (-2, SHOP)], bill=True)
@example(entries=[0, -3, -4], rows=[(-9, WATER), (0, WATER)], bill=False)
def test_no_order_and_no_later_pass_changes_what_matches(
    migrated_engine: Engine, entries: list[int], rows: list[tuple[int, str]], bill: bool
) -> None:
    """Manual transactions of one amount beside a bill of it, with dates in
    and past the window. In every order, one pass or many, a manual
    transaction matches exactly when one bank transaction fits it and nothing
    else could claim that one, read off the dates alone; and what matches
    altogether is the same."""
    typed, bills, banked = _build(migrated_engine, entries, rows, bill)
    days = appsettings.entry_match_days()
    fits = {
        entry: {
            row
            for row, (posted, _) in zip(banked, rows, strict=True)
            if abs(posted - dated) <= days
        }
        for entry, dated in zip(typed, entries, strict=True)
    }
    with _session() as session:
        billed = {
            row
            for row in banked
            for occurrence in bills
            if matching._claim(
                session, matching._load_tx(session, occurrence), matching._load_tx(session, row)
            )
        }
        assert session.get_one(Transaction, typed[0]).schedule_id is None
    sole = {
        (entry, row)
        for entry, own in fits.items()
        if len(own) == 1
        for row in own - billed
        if not any(row in theirs for other, theirs in fits.items() if other != entry)
    }
    orders = list(itertools.permutations(typed + bills))
    ends = []
    for order in (orders[0], orders[-1], orders[len(orders) // 2]):
        for settled in (False, True):
            ends.append(_confirmed(_end_state(list(order), until_settled=settled)))
    assert all(end == ends[0] for end in ends)
    assert {(entry, row) for entry, row in ends[0] if entry in fits} == sole
