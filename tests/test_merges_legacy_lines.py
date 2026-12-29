"""Lines in the old shape (decision 118: bank rows voided into the split):
settled, never waiting, never matched, never held by the true-up, refused by
a merge (review of PR #1049, BLOCKER 1), and listed nowhere. Some carry a
kept merge (decision 221), written when a release converted what it could;
others never met such a release and carry none. Both read the same. Saving
the split without the bank row releases it."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import historical_edits, merges, split_backing, splits
from purser.models import Event, Transaction
from tests.conftest import today
from tests.test_merges_starting_figure import _token
from tests.test_migration_merges import Ledger, _balances

D = Decimal


def test_legacy_backed_line_is_not_waiting_nor_matched(clean_db: None, db_session: Session) -> None:
    """The review's repro: an unrelated deposit of the same figure (an
    employer match) must not settle a line the old backing already settles."""
    book = Ledger(db_session)
    backer = book.row(book.plan, "100.00", 12)
    book.backed_split("700.00", 20, [(book.plan, "-100.00", [backer])])
    book.row(book.plan, "100.00", 10)
    db_session.flush()
    before = _balances(db_session)
    assert before["assets.plan"] == D("200.00")  # old backer counted once, match once

    assert merges.waiting_entries(db_session, account_ids=[book.plan.id]) == []
    assert merges.held_for_waiting(db_session, book.plan, today()) == (D("0.00"), 0)
    assert split_backing.settle_arrivals(db_session) == 0
    db_session.flush()
    assert _balances(db_session)["assets.plan"] == before["assets.plan"]


def _left_line(book: Ledger, *, kept: bool) -> tuple[Transaction, Transaction]:
    """A line settled the old way, with its kept merge or none, and an
    unrelated row of the same figure that could otherwise settle it."""
    session = book.session
    backer = book.row(book.plan, "100.00", 12)
    head = book.backed_split("700.00", 20, [(book.plan, "-100.00", [backer])])
    other = book.row(book.plan, "100.00", 10)
    session.flush()
    if kept:
        (entry,) = merges.split_entries(session, head)
        merges.record_legacy_keep(session, entry, actor_token_id=None, reason="test")
    return head, other


@pytest.mark.parametrize("closed", [None, "own", "destination"])
@pytest.mark.parametrize("kept", [True, False])
def test_an_old_shape_line_is_settled_and_listed_nowhere(
    clean_db: None, db_session: Session, kept: bool, closed: str | None
) -> None:
    book = Ledger(db_session)
    head, other = _left_line(book, kept=kept)
    if closed is not None:
        account = book.checking if closed == "own" else book.plan
        account.closed_at = account.created_at
        db_session.flush()
    before = _balances(db_session)

    (entry,) = merges.split_entries(db_session, head)
    assert entry.settled and entry.legacy and entry.kept is kept
    cover = merges.coverage(db_session, book.plan)
    assert not merges.is_waiting(entry, cover)
    assert not merges.is_matchable(entry, cover)
    assert merges.open_entries(db_session, account_ids=[book.plan.id]) == []
    assert merges.waiting_entries(db_session, account_ids=[book.plan.id]) == []
    assert merges.held_for_waiting(db_session, book.plan, today()) == (D("0.00"), 0)
    assert split_backing.settle_arrivals(db_session) == 0
    if closed is None:
        with pytest.raises(merges.MergeError, match="matched the old way"):
            merges.merge(
                db_session,
                entries=[merges.EntryRef(head.id, entry.line)],
                row_ids=[other.id],
                token=None,
            )
    db_session.flush()
    assert _balances(db_session) == before
    assert merges.attention_items(db_session) == []
    assert merges.attention_count(db_session) == 0


def _lines(
    session: Session, head: Transaction, backing: tuple[uuid.UUID, ...]
) -> list[splits.LineInput]:
    return [
        splits.LineInput(
            target=line["target"],
            amount=line["amount"],
            memo=line["memo"],
            backing_ids=backing if line["kind"] == "account" else (),
        )
        for line in splits.describe_lines(session, head)
    ]


def test_saving_a_split_keeps_or_releases_a_line_without_a_keep(
    clean_db: None, db_session: Session
) -> None:
    """With no kept merge beside it: saving the split with the bank row named
    changes nothing; saving it without the row brings the row back as it was,
    says so (``transaction.split_backing_removed``), and the line waits for
    it like any other."""
    book = Ledger(db_session)
    head, _other = _left_line(book, kept=False)
    token = _token(db_session)
    (backer,) = splits.current_backers(db_session, head)
    bank_hash = backer.content_hash
    before = _balances(db_session)

    out = splits.split_transaction(
        db_session, tx_id=head.id, lines=_lines(db_session, head, (backer.id,)), token=token
    )
    db_session.flush()
    assert out["restored_ids"] == []
    now = db_session.get(Transaction, uuid.UUID(out["transaction_id"]))
    assert now is not None
    (entry,) = merges.split_entries(db_session, now)
    assert entry.legacy and entry.settled
    assert _balances(db_session) == before

    out = splits.split_transaction(
        db_session, tx_id=now.id, lines=_lines(db_session, now, ()), token=token
    )
    db_session.flush()
    (restored_id,) = out["restored_ids"]
    restored = db_session.get(Transaction, uuid.UUID(restored_id))
    assert restored is not None
    assert (restored.status, restored.content_hash) == ("posted", bank_hash)
    (event,) = db_session.execute(
        select(Event).where(Event.type == splits.EVENT_BACKING_REMOVED)
    ).scalars()
    assert event.payload["restored_id"] == restored_id
    assert event.payload["reason"] == "transaction.split"
    now = db_session.get(Transaction, uuid.UUID(out["transaction_id"]))
    assert now is not None
    (entry,) = merges.split_entries(db_session, now)
    assert not entry.legacy and not entry.settled
    assert [e.root for e in merges.waiting_entries(db_session, account_ids=[book.plan.id])] == [
        entry.root
    ]
    # Both count until they are merged, as for any unbacked line.
    assert _balances(db_session)["assets.plan"] == before["assets.plan"] + D("100.00")
    merges.merge(
        db_session,
        entries=[merges.EntryRef(now.id, entry.line)],
        row_ids=[restored.id],
        token=None,
    )
    db_session.flush()
    assert _balances(db_session) == before


def test_taking_the_keep_back_leaves_the_line_matched(clean_db: None, db_session: Session) -> None:
    """Unmerge on such a line ends the record only: its row stays folded into
    the split, no balance changes and nothing waits."""
    book = Ledger(db_session)
    head, _other = _left_line(book, kept=True)
    before = _balances(db_session)
    (entry,) = merges.split_entries(db_session, head)
    assert entry.merge_id is not None
    merges.unmerge(db_session, merge_id=entry.merge_id, token=None)
    db_session.flush()
    (entry,) = merges.split_entries(db_session, head)
    assert entry.legacy and entry.settled and not entry.kept
    assert merges.waiting_entries(db_session, account_ids=[book.plan.id]) == []
    assert _balances(db_session) == before


@pytest.mark.parametrize("names_the_row", [False, True])
def test_a_same_lines_re_split_that_leaves_a_kept_lines_row_out_ends_the_keep(
    clean_db: None, db_session: Session, names_the_row: bool
) -> None:
    """A compatible resubmission keeps the folded bank row. Explicit removal
    releases it for a new merge after the settlement changes are reviewed."""
    book = Ledger(db_session)
    head, _other = _left_line(book, kept=True)
    (backer,) = splits.current_backers(db_session, head)
    before = _balances(db_session)
    lines = _lines(db_session, head, (backer.id,) if names_the_row else ())
    out = splits.split_transaction(db_session, tx_id=head.id, lines=lines, token=_token(db_session))
    db_session.flush()
    now = db_session.get(Transaction, uuid.UUID(out["transaction_id"]))
    assert now is not None
    (entry,) = merges.split_entries(db_session, now)
    assert out["restored_ids"] == []
    assert entry.kept and entry.settled
    assert _balances(db_session) == before
    assert merges.attention_count(db_session) == 0
    token = _token(db_session)
    change = historical_edits.HistoricalEditIn.model_validate(
        {
            "lines": [
                {"category": line.target, "amount": line.amount, "backing_ids": []}
                for line in lines
            ]
        }
    )
    review = historical_edits.preview(db_session, now.id, change, token)
    assert {m["kind"] for m in review["remove_matches"]} == {"merge", "legacy_backing"}
    result = historical_edits.apply(
        db_session,
        now.id,
        change,
        token,
        approved=review["preview_token"],
        retry=uuid.uuid4(),
        remove_matches=True,
    )
    now = db_session.get(Transaction, uuid.UUID(result["transaction_id"]))
    assert now is not None
    (entry,) = merges.split_entries(db_session, now)
    restored_id = str(historical_edits._head(db_session, backer.id).id)
    assert not entry.kept and not entry.settled and not entry.legacy
    assert [e.root for e in merges.waiting_entries(db_session, account_ids=[book.plan.id])] == [
        entry.root
    ]
    # One entry and one row of its amount are a one-to-one match, never a
    # combination (decision 227): the register's list shows both.
    assert merges.attention_count(db_session) == 0
    (listed,) = merges.attention_items(db_session, account_id=book.plan.id, everything=True)
    assert [e["transaction_id"] for e in listed["entries"]] == [str(now.id)]
    assert restored_id in [r["transaction_id"] for r in listed["rows"]]
    assert listed["combinations"] == [] and listed["reconcile_count"] == 0
    # Both count until the person merges them, as for any unbacked line.
    assert _balances(db_session)["assets.plan"] == before["assets.plan"] + D("100.00")
    merges.merge(
        db_session,
        entries=[merges.EntryRef(now.id, entry.line)],
        row_ids=[uuid.UUID(restored_id)],
        token=None,
    )
    db_session.flush()
    assert _balances(db_session) == before
