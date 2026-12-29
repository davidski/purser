# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""An account with very many transactions nobody cleared can still be read (#1665).

Synthetic data only, dated from the pinned clock.
"""

import uuid
from datetime import timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import select, text

from purser import clearing, db
from purser.models import Account
from tests.conftest import today
from tests.test_bank_snapshot import connected  # noqa: F401 (fixture re-export)
from tests.test_clearing_marks import GROCERIES


def seed_manual_rows(account_id: uuid.UUID, n: int) -> None:
    """``n`` posted manual transactions of -1.00 on the account, twenty a day
    back from today, each side open. Written set-based, without the triggers,
    which open the sides of an ordinary write."""
    with db.get_sessionmaker().begin() as session:
        category = session.scalars(select(Account.id).where(Account.path == GROCERIES)).one()
        session.execute(text("SET LOCAL session_replication_role = replica"))
        session.execute(
            text(
                "CREATE TEMP TABLE seed ON COMMIT DROP AS"
                " SELECT gen_random_uuid() AS id, i FROM generate_series(1, :n) i"
            ),
            {"n": n},
        )
        session.execute(
            text(
                "INSERT INTO transactions (id, stable_id, date, status, origin)"
                " SELECT id, id, CAST(:today AS date) - (i / 20)::int, 'posted', 'human' FROM seed"
            ),
            {"today": today()},
        )
        session.execute(
            text(
                "INSERT INTO postings (transaction_id, account_id, amount, currency)"
                " SELECT id, CAST(:account AS uuid), -1, 'USD' FROM seed"
                " UNION ALL SELECT id, CAST(:category AS uuid), 1, 'USD' FROM seed"
            ),
            {"account": str(account_id), "category": str(category)},
        )
        session.execute(
            text(
                "INSERT INTO clearing_open (transaction_id, account_id)"
                " SELECT id, CAST(:account AS uuid) FROM seed"
            ),
            {"account": str(account_id)},
        )
    with db.get_engine().connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text("ANALYZE"))


def test_twenty_thousand_not_cleared_sides_are_read(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    """One ``IN`` of every (transaction, account) pair ran Postgres out of
    stack. The stored marks are looked up by one array instead."""
    account_id, _ = connected
    with db.get_sessionmaker().begin() as session:
        session.get_one(Account, account_id).feed_start = today() - timedelta(days=2_000)
    seed_manual_rows(account_id, 20_000)
    with db.get_sessionmaker()() as session:
        account = session.get_one(Account, account_id)
        sides = clearing.balance_sides(session, [account], today())
    assert len(sides) == 20_000
    assert sum((side.amount for side in sides.values()), Decimal(0)) == -20_000
