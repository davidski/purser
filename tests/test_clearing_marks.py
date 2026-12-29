# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""A person or an agent marks a posted row cleared; a reconcile clears the rows
its statement covered (issue #1455, decisions 392 and 393).

A posted row no bank row will ever back (rebuilt from a statement after a feed
gap, a refund restored by hand) stayed "not cleared" for good: the balance
summary kept an unexplained difference and the Not cleared view never emptied.
A stored mark clears a side no bank row backs, a manual transaction's included
(decision 457); the bank's own evidence still wins, a pending one too. Choosing
what a reconcile clears is in tests/test_reconcile_included.py.

Synthetic data only, dated from the pinned clock.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import db, ledger
from purser.core import ledger as core
from purser.models import Account, AuditLog
from tests import test_mcp
from tests.conftest import now, today
from tests.test_bank_snapshot import (
    PATH,
    _archive,
    _bank,
    _feed_transaction,
    _token,
    connected,  # noqa: F401 (fixture re-export)
)

live_server = test_mcp.live_server
OTHER = "assets.other_fed"
WALLET = "assets.wallet"
LOAN = "liabilities.loan"
GROCERIES = "expenses.groceries"


def _ok(resp: Any) -> Any:
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _row(
    client: TestClient,
    amount: str,
    status: str = "posted",
    *,
    days: int = 0,
    account: str = PATH,
    category: str = GROCERIES,
) -> str:
    return str(
        _ok(
            client.post(
                "/transactions",
                json={
                    "account": account,
                    "category": category,
                    "amount": amount,
                    "date": (today() + timedelta(days=days)).isoformat(),
                    "status": status,
                },
            )
        )["id"]
    )


def _mark(client: TestClient, tx_id: str, cleared: bool = True, **body: Any) -> Any:
    return client.put(f"/transactions/{tx_id}/cleared", json={"cleared": cleared, **body})


def _summary(client: TestClient, account_id: uuid.UUID) -> dict[str, Any]:
    snapshot = _ok(client.get(f"/accounts/{account_id}"))["bank_snapshot"]
    return dict(snapshot["comparison"])


def _not_cleared(client: TestClient, account: str = PATH) -> set[str]:
    page = _ok(client.get("/transactions", params={"account": account, "status": "unmatched"}))
    return {row["id"] for row in page["items"]}


def _actions(action: str) -> list[AuditLog]:
    with db.get_sessionmaker()() as session:
        return list(session.scalars(select(AuditLog).where(AuditLog.action == action)))


def _other_fed(connection_id: uuid.UUID) -> None:
    with db.get_sessionmaker().begin() as session:
        ledger.create_account(
            session,
            name="Other fed",
            type_="savings",
            path=OTHER,
            connection_id=connection_id,
            external_id="BANK-OTHER-1",
            actor_token_id=None,
        )


def test_a_posted_row_no_bank_row_backs_can_be_marked_and_unmarked(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    """The issue's case: the bank already has the money, the feed never sent
    the row. Before the mark the summary cannot explain the gap."""
    account_id, connection_id = connected
    _archive(connection_id, [_bank(balance="-50.00", **{"balance-date": today().isoformat()})])
    rebuilt = _row(admin_client, "-50.00", days=-3)

    before = _summary(admin_client, account_id)
    assert Decimal(before["difference"]) == 0
    assert before["not_cleared_count"] == 1
    assert Decimal(before["not_cleared_total"]) == Decimal("-50.00")
    assert Decimal(before["unexplained_difference"]) == Decimal("50.00")
    assert _not_cleared(admin_client) == {rebuilt}

    marked = _ok(_mark(admin_client, rebuilt))
    assert marked["clearing_status"] == "cleared"
    assert marked["clearing_marked"] is True
    assert marked["clearing_date"] == today().isoformat()
    after = _summary(admin_client, account_id)
    assert after["not_cleared_count"] == after["uncleared_count"] == 0
    assert Decimal(after["not_cleared_total"]) == 0
    assert Decimal(after["cleared_balance"]) == Decimal("-50.00")
    assert Decimal(after["unexplained_difference"]) == 0
    assert _not_cleared(admin_client) == set()

    # Repeating changes nothing and writes no second audit row.
    _ok(_mark(admin_client, rebuilt))
    assert len(_actions("transaction.mark_cleared")) == 1
    history = _ok(admin_client.get(f"/transactions/{rebuilt}/history"))
    assert "Marked cleared" in str(history)

    unmarked = _ok(_mark(admin_client, rebuilt, cleared=False))
    assert unmarked["clearing_status"] == "not_cleared"
    assert unmarked["clearing_marked"] is False
    assert _summary(admin_client, account_id) == before
    _ok(_mark(admin_client, rebuilt, cleared=False))
    assert len(_actions("transaction.unmark_cleared")) == 1


def test_the_mark_survives_a_correction_of_the_posted_row(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    _, _ = connected
    _ok(
        admin_client.post(
            "/categories",
            json={"name": "Dining", "type": "category_expense", "path": "expenses.dining"},
        )
    )
    row = _row(admin_client, "-21.00", days=-1)
    _ok(_mark(admin_client, row))
    corrected = _ok(
        admin_client.patch(f"/transactions/{row}", json={"category": "expenses.dining"})
    )
    assert corrected["id"] == row
    assert corrected["clearing_status"] == "cleared"
    assert corrected["clearing_marked"] is True


def test_a_manual_transaction_waiting_for_its_bank_row_is_marked(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    """It stays pending and still waits for its bank row (decision 457)."""
    account_id, connection_id = connected
    _archive(connection_id, [_bank(balance="-19.00", **{"balance-date": today().isoformat()})])
    row = _row(admin_client, "-19.00", "pending", days=-1)
    before = _summary(admin_client, account_id)
    assert Decimal(before["unexplained_difference"]) == Decimal("19.00")
    marked = _ok(_mark(admin_client, row))
    assert (marked["status"], marked["clearing_status"]) == ("pending", "cleared")
    assert marked["clearing_marked"] is True
    assert row not in _not_cleared(admin_client)
    (listed,) = _ok(admin_client.get("/transactions", params={"account": PATH}))["items"]
    assert (listed["clearing_status"], listed["unmatched"]) == ("cleared", "hand_entry")
    after = _summary(admin_client, account_id)
    assert (after["not_cleared_count"], Decimal(after["unexplained_difference"])) == (0, 0)
    assert Decimal(after["cleared_balance"]) == Decimal("-19.00")
    _ok(_mark(admin_client, row, cleared=False))
    assert _summary(admin_client, account_id) == before
    assert len(_actions("transaction.unmark_cleared")) == 1


def test_a_transfer_still_expected_is_entered_when_marked(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    _, connection_id = connected
    _other_fed(connection_id)

    def transfer(days: int) -> str:
        return str(
            _ok(
                admin_client.post(
                    "/transactions/transfer",
                    json={
                        "from_account": PATH,
                        "to_account": OTHER,
                        "amount": "60.00",
                        "date": (today() + timedelta(days=days)).isoformat(),
                        "status": "expected",
                    },
                )
            )["id"]
        )

    row = transfer(-1)
    marked = _ok(_mark(admin_client, row, account=OTHER))
    assert (marked["status"], marked["clearing_status"]) == ("pending", "cleared")
    assert row not in _not_cleared(admin_client, OTHER)
    assert row in _not_cleared(admin_client, PATH)
    assert len(_actions("transaction.enter")) == 1
    # One dated ahead is a plan: no bank's balance has it.
    planned = _mark(admin_client, transfer(3), account=OTHER)
    assert planned.status_code == 422 and "no clearing mark" in planned.json()["detail"]


def test_a_bank_pending_is_not_marked(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    _, connection_id = connected
    row = _feed_transaction("-10", core.Status.PENDING, _archive(connection_id, [_bank()]))
    refused = _mark(admin_client, row)
    assert refused.status_code == 422, refused.text
    assert "clears when the bank posts it" in refused.json()["detail"]
    # Unmarking is always allowed: nothing is stored, nothing changes.
    _ok(_mark(admin_client, row, cleared=False))
    assert _actions("transaction.unmark_cleared") == []


def test_sides_with_no_clearing_mark_are_refused(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    _, _ = connected
    _ok(admin_client.post("/accounts", json={"name": "Loan", "type": "loan", "path": LOAN}))
    for row in (
        _row(admin_client, "-5.00", account=LOAN, days=-1),  # follows its balance
        _row(admin_client, "-7.00", days=2),  # a future row
    ):
        refused = _mark(admin_client, row)
        assert refused.status_code == 422, refused.text
        assert "no clearing mark" in refused.json()["detail"]
    other = _mark(admin_client, _row(admin_client, "-8.00", days=-1), account=LOAN)
    assert other.status_code == 422, other.text
    # The default side of a transfer from the loan is the loan's: the
    # answer names it and says how to mark the other side.
    transfer = _ok(
        admin_client.post(
            "/transactions/transfer",
            json={
                "from_account": LOAN,
                "to_account": PATH,
                "amount": "9.00",
                "date": (today() - timedelta(days=1)).isoformat(),
                "status": "posted",
            },
        )
    )["id"]
    refused = _mark(admin_client, transfer)
    assert refused.status_code == 422, refused.text
    assert LOAN in refused.json()["detail"] and "Pass account" in refused.json()["detail"]
    _ok(_mark(admin_client, transfer, account=PATH))
    assert len(_actions("transaction.mark_cleared")) == 1


def test_a_closed_account_is_read_only(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    account_id, _ = connected
    row = _row(admin_client, "-6.00", days=-1)
    with db.get_sessionmaker().begin() as session:
        session.get(Account, account_id).closed_at = now()  # type: ignore[union-attr]
    refused = _mark(admin_client, row)
    assert refused.status_code == 422, refused.text
    assert "closed" in refused.json()["detail"]
    assert _actions("transaction.mark_cleared") == []


def test_bank_evidence_wins_over_a_stored_mark(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    """A bank-posted row keeps the bank's check: the mark is stored,
    harmlessly. A bank pending posted locally is still pending at the bank,
    so it is not marked."""
    _, connection_id = connected
    raw_id = _archive(connection_id, [_bank()])
    posted = _feed_transaction("-11", core.Status.POSTED, raw_id)
    detail = _ok(_mark(admin_client, posted))
    assert (detail["clearing_status"], detail["clearing_marked"]) == ("cleared", False)
    pending = _feed_transaction("-10", core.Status.PENDING, raw_id)
    _ok(admin_client.post(f"/transactions/{pending}/post"))
    refused = _mark(admin_client, pending)
    assert refused.status_code == 422 and "lists this transaction as pending" in refused.text
    assert len(_actions("transaction.mark_cleared")) == 1


def test_a_line_of_an_edited_file_split_shows_its_mark(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    """A file's row has no clearing mark, but a line a person added to it
    waits for its bank row like any other."""
    account_id, connection_id = connected
    _archive(connection_id, [_bank(balance="200.00", **{"balance-date": today().isoformat()})])
    _ok(admin_client.post("/accounts", json={"name": "Wallet", "type": "cash", "path": WALLET}))
    on = today() - timedelta(days=5)
    _ok(
        admin_client.post(
            "/import/qif",
            json={
                "content": "!Account\nNFile Wallet\nTCash\n^\n!Type:Cash\n"
                f"D{on:%m/%d/%Y}\nT700.00\nCX\nPExample File Deposit\n^\n",
                "account_map": {"File Wallet": WALLET},
            },
        )
    )
    (deposit,) = _ok(admin_client.get("/transactions", params={"account": WALLET}))["items"]
    split = _ok(
        admin_client.put(
            f"/transactions/{deposit['id']}/split",
            json={
                "lines": [
                    {"category": GROCERIES, "amount": "900.00"},
                    {"category": f"[{PATH}]", "amount": "-200.00"},
                ]
            },
        )
    )["transaction_id"]

    def listed() -> tuple[Any, ...]:
        (row,) = _ok(admin_client.get("/transactions", params={"account": PATH}))["items"]
        return row["clearing_status"], row["clearing_marked"]

    assert listed() == (None, False)
    before = _summary(admin_client, account_id)
    assert Decimal(before["cleared_balance"]) == 0
    for _ in range(2):  # repeating it changes nothing
        marked = _ok(_mark(admin_client, split, account=PATH))
        assert (marked["clearing_status"], marked["clearing_marked"]) == ("cleared", True)
        assert marked["clearing_date"] == today().isoformat()
        assert listed() == ("cleared", True)
        assert split not in _not_cleared(admin_client)
        assert Decimal(_summary(admin_client, account_id)["cleared_balance"]) == Decimal("200.00")
    assert len(_actions("transaction.mark_cleared")) == 1
    _ok(_mark(admin_client, split, cleared=False, account=PATH))
    assert listed() == (None, False)
    assert _summary(admin_client, account_id) == before


def test_an_entry_dated_before_the_feed_shows_its_mark(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    """Not cleared lists it though its side has no mark of its own."""
    account_id, _ = connected
    with db.get_sessionmaker().begin() as session:
        session.get_one(Account, account_id).feed_start = today() - timedelta(days=5)
    row = _row(admin_client, "-19.00", "pending", days=-9)
    assert row in _not_cleared(admin_client)
    assert _ok(admin_client.get(f"/transactions/{row}"))["clearing_status"] is None
    for _ in range(2):
        marked = _ok(_mark(admin_client, row))
        assert (marked["clearing_status"], marked["clearing_marked"]) == ("cleared", True)
    assert row not in _not_cleared(admin_client)
    assert len(_actions("transaction.mark_cleared")) == 1


def test_each_side_of_a_transfer_is_marked_on_its_own(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    _, connection_id = connected
    _other_fed(connection_id)
    transfer = str(
        _ok(
            admin_client.post(
                "/transactions/transfer",
                json={
                    "from_account": PATH,
                    "to_account": OTHER,
                    "amount": "60.00",
                    "date": (today() - timedelta(days=1)).isoformat(),
                    "status": "posted",
                },
            )
        )["id"]
    )
    assert transfer in _not_cleared(admin_client, OTHER)
    _ok(_mark(admin_client, transfer, account=OTHER))
    assert transfer not in _not_cleared(admin_client, OTHER)
    assert transfer in _not_cleared(admin_client, PATH)
    # Omitted, the side is the one the register row shows: the outflow.
    _ok(_mark(admin_client, transfer))
    assert transfer not in _not_cleared(admin_client, PATH)


@pytest.mark.parametrize("basis", ["posted", "pending_inclusive"])
def test_a_reconcile_clears_the_posted_rows_its_statement_covered(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient, basis: str
) -> None:
    account_id, _ = connected
    as_of = today() - timedelta(days=2)
    covered = _row(admin_client, "-38.40", days=-5)
    later = _row(admin_client, "-50.00", days=-1)
    waiting = _row(admin_client, "-19.00", "pending", days=-4)

    def reconcile(dry_run: bool) -> dict[str, Any]:
        return dict(
            _ok(
                admin_client.post(
                    f"/accounts/{account_id}/reconcile",
                    json={
                        "as_of": as_of.isoformat(),
                        "statement_balance": "-38.40" if basis == "posted" else "-57.40",
                        "basis": basis,
                        "dry_run": dry_run,
                    },
                )
            )
        )

    preview = reconcile(True)
    assert preview["rows_cleared"] == 1
    assert Decimal(preview["adjustment"]) == 0
    assert _not_cleared(admin_client) == {covered, later, waiting}

    done = reconcile(False)
    assert done["rows_cleared"] == 1
    assert _not_cleared(admin_client) == {later, waiting}
    detail = _ok(admin_client.get(f"/transactions/{covered}"))
    assert (detail["clearing_status"], detail["clearing_marked"]) == ("cleared", True)
    (audit_row,) = _actions("account.reconcile")
    assert audit_row.before_after["after"]["cleared"] == [covered]

    assert reconcile(False)["rows_cleared"] == 0
    # A reconcile's mark is a mark like any other: one click takes it away.
    _ok(_mark(admin_client, covered, cleared=False))
    assert covered in _not_cleared(admin_client)


def test_a_reconcile_that_names_nothing_leaves_a_waiting_split_entry_waiting(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    """A split's line waits for the destination's receipt (decision 306) until
    a person says the bank's balance has it."""
    account_id, _ = connected
    _ok(admin_client.post("/accounts", json={"name": "Wallet", "type": "cash", "path": WALLET}))
    _ok(
        admin_client.post(
            "/categories",
            json={"name": "Salary", "type": "category_income", "path": "income.salary"},
        )
    )
    pay = _row(admin_client, "1000.00", account=WALLET, category="income.salary", days=-3)
    split = _ok(
        admin_client.put(
            f"/transactions/{pay}/split",
            json={
                "lines": [
                    {"category": "income.salary", "amount": "1200.00"},
                    {"category": f"[{PATH}]", "amount": "-200.00"},
                ]
            },
        )
    )
    split_id = str(split["transaction_id"])
    assert split_id in _not_cleared(admin_client)
    done = _ok(
        admin_client.post(
            f"/accounts/{account_id}/reconcile",
            json={"as_of": today().isoformat(), "statement_balance": "0", "dry_run": True},
        )
    )
    assert done["rows_cleared"] == 0
    marked = _ok(_mark(admin_client, split_id, account=PATH))
    assert (marked["clearing_status"], marked["clearing_marked"]) == ("cleared", True)
    assert split_id not in _not_cleared(admin_client)


class TestMcp:
    """The tool needs a bank feed to have a mark to set, so its repeat is
    proven here (test_mcp_toolmeta's FEED_PROVEN)."""

    def test_mark_cleared_over_mcp(
        self,
        connected: tuple[uuid.UUID, uuid.UUID],
        admin_client: TestClient,
        live_server: test_mcp.LiveServer,
    ) -> None:
        row = _row(admin_client, "-30.00", days=-2)
        _, connection_id = connected
        waiting = _feed_transaction(
            "-31.00", core.Status.PENDING, _archive(connection_id, [_bank()])
        )
        marked, repeated, listed, refused, unmarked = test_mcp._mcp_call(
            live_server.url,
            _token(admin_client, ["read", "write"]),
            [
                ("mark_cleared", {"transaction_id": row}),
                ("mark_cleared", {"transaction_id": row}),
                ("search_transactions", {"account": PATH, "status": ["posted"]}),
                ("mark_cleared", {"transaction_id": waiting}),
                ("mark_cleared", {"transaction_id": row, "cleared": False}),
            ],
        )
        assert marked["clearing_status"] == "cleared" and marked["clearing_marked"] is True
        assert marked["id"] == row
        # A repeat changes nothing: one mark, one audit row.
        assert repeated == marked
        assert len(_actions("transaction.mark_cleared")) == 1
        (item,) = listed["items"]
        assert item["clearing_marked"] is True
        assert "clears when the bank posts it" in refused["error"]
        assert unmarked["clearing_status"] == "not_cleared" and "clearing_marked" not in unmarked
