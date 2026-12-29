"""Bank rows folded into a split the old way (decision 118: void,
``superseded_by`` the split) follow the split when its row is replaced
(#1597). Left on the replaced row, they no longer settled their line: it
waited again, an unrelated deposit could be merged into it (its money lost),
and removing the split did not bring the folded row back.

Each case runs on a line with no record beside it and on one with a kept
merge, on a split with a second, open ``[Account]`` line."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from purser import historical_edits, merges, splits
from purser.models import Transaction
from tests.test_merges_starting_figure import _token
from tests.test_migration_merges import Ledger, _balances

D = Decimal
KEPT = pytest.mark.parametrize("kept", [False, True], ids=["no-record", "kept"])


def _head(session: Session, tx_id: uuid.UUID) -> Transaction:
    session.flush()
    return historical_edits._head(session, tx_id)


def _entries(session: Session, head: Transaction) -> dict[uuid.UUID, merges.Entry]:
    return {e.account.id: e for e in merges.split_entries(session, head)}


def _fold(book: Ledger, *, kept: bool) -> tuple[Transaction, Transaction]:
    """A split with an old-shape [plan] line and an open [hsa] line, and the
    bank row folded into the first."""
    backer = book.row(book.plan, "100.00", 12)
    head = book.backed_split(
        "700.00", 20, [(book.plan, "-100.00", [backer]), (book.hsa, "-50.00", [])]
    )
    if kept:
        entry = _entries(book.session, head)[book.plan.id]
        merges.record_legacy_keep(book.session, entry, actor_token_id=None, reason="test")
    return head, backer


def _assert_old_line_stands(
    book: Ledger, head: Transaction, backer: Transaction, stranger: Transaction, *, kept: bool
) -> None:
    session = book.session
    entry = _entries(session, head)[book.plan.id]
    assert entry.legacy and entry.settled and entry.kept is kept
    assert [b.id for b in splits.current_backers(session, head)] == [backer.id]
    assert merges.waiting_entries(session, account_ids=[book.plan.id]) == []
    with pytest.raises(merges.MergeError, match="matched the old way"):
        merges.merge(
            session,
            entries=[merges.EntryRef(head.id, entry.line)],
            row_ids=[stranger.id],
            token=None,
        )


@KEPT
@pytest.mark.parametrize("ending", ["unsplit", "saved without the row"])
def test_the_folded_row_follows_a_merge_of_another_line_and_back(
    clean_db: None, db_session: Session, kept: bool, ending: str
) -> None:
    book = Ledger(db_session)
    head, backer = _fold(book, kept=kept)
    bank = (backer.content_hash, backer.date, D("100.0000"))
    stranger = book.row(book.plan, "100.00", 10)  # an unrelated deposit of the same amount
    plan = _balances(db_session)["assets.plan"]
    row = book.row(book.hsa, "50.00", 11)
    line = _entries(db_session, head)[book.hsa.id].line

    made = merges.merge(
        db_session, entries=[merges.EntryRef(head.id, line)], row_ids=[row.id], token=None
    )
    merged = _head(db_session, head.id)
    assert merged.id != head.id
    _assert_old_line_stands(book, merged, backer, stranger, kept=kept)
    assert _balances(db_session)["assets.plan"] == plan

    merges.unmerge(db_session, merge_id=uuid.UUID(made["merge_id"]), token=None)
    back = _head(db_session, head.id)
    assert back.id != merged.id
    _assert_old_line_stands(book, back, backer, stranger, kept=kept)
    assert _balances(db_session)["assets.plan"] == plan

    token = _token(db_session)
    if ending == "unsplit":
        splits.unsplit_transaction(db_session, tx_id=back.id, token=token)
    else:
        change = historical_edits.HistoricalEditIn.model_validate(
            {
                "lines": [
                    {"category": item["target"], "amount": item["amount"], "backing_ids": []}
                    for item in splits.describe_lines(db_session, back)
                ]
            }
        )
        view = historical_edits.preview(db_session, back.id, change, token)
        historical_edits.apply(
            db_session,
            back.id,
            change,
            token,
            approved=view["preview_token"],
            retry=uuid.uuid4(),
            remove_matches=True,
        )
    restored = _head(db_session, backer.id)
    assert restored.id != backer.id and restored.status == "posted"
    leg = next(p for p in restored.postings if not p.account.is_virtual)
    assert (restored.content_hash, restored.date, leg.amount) == bank
    # The bank row counts by itself again: 100.00, as before the split. A
    # split that still has its line counts that line too, until it is merged.
    line_leg = D("0.00") if ending == "unsplit" else D("100.00")
    assert _balances(db_session)["assets.plan"] == plan + line_leg
    waiting = merges.waiting_entries(db_session, account_ids=[book.plan.id])
    assert len(waiting) == (0 if ending == "unsplit" else 1)
