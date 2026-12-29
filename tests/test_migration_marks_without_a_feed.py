"""Migration 0153 (issue #1665): what an account without a bank feed starts from.

What its last standing reconcile covered is marked cleared, and what came
after, or an account nobody reconciled, is not. File history, an opening
balance and an adjustment get no mark. Runs against a scratch database in the
session's Postgres container. Synthetic data only.
"""

import os
import time
import uuid
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

D = date


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_marks_no_feed WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_marks_no_feed"))
    admin.dispose()
    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_marks_no_feed"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


class Ledger:
    def __init__(self, conn: sa.Connection) -> None:
        self.conn = conn

    def one(self, statement: str, **params: Any) -> Any:
        return self.conn.execute(sa.text(statement), params).scalar_one()

    def account(self, name: str, type_: str = "checking", **columns: Any) -> uuid.UUID:
        values = {"path": f"assets.{name}", "virtual": False, "fed": None, "start": None, **columns}
        return self.one(  # type: ignore[no-any-return]
            "INSERT INTO accounts (name, type, path, is_virtual, connection_id, feed_start)"
            " VALUES (:name, :type, CAST(:path AS ltree), :virtual, :fed, :start)"
            " ON CONFLICT (path) DO UPDATE SET name = EXCLUDED.name RETURNING id",
            name=name,
            type=type_,
            **values,
        )

    def row(self, legs: dict[uuid.UUID, int], on: date, **columns: Any) -> uuid.UUID:
        values = {"status": "posted", "origin": "human", "reverses": None, "stable": None}
        tx: uuid.UUID = self.one(
            "INSERT INTO transactions (id, stable_id, date, status, origin, reverses_id,"
            " is_reversal) SELECT n.id, COALESCE(CAST(:stable AS uuid), n.id), :on,"
            " :status, :origin, :reverses, FALSE"
            " FROM (SELECT gen_random_uuid() AS id) n RETURNING id",
            on=on,
            **{**values, **columns},
        )
        for account, amount in legs.items():
            self.conn.execute(
                sa.text(
                    "INSERT INTO postings (transaction_id, account_id, amount, currency)"
                    " VALUES (:t, :a, :n, 'USD')"
                ),
                {"t": tx, "a": account, "n": amount},
            )
        return tx

    def reconciled(self, account: uuid.UUID, on: date, adjustment: uuid.UUID | None = None) -> None:
        self.conn.execute(
            sa.text(
                "INSERT INTO account_reconciliations"
                " (account_id, as_of, basis, target_balance, adjustment, adjustment_tx_id)"
                " VALUES (:a, :on, 'posted', 0, :n, :t)"
            ),
            {"a": account, "on": on, "n": 5 if adjustment else 0, "t": adjustment},
        )


def test_the_start_state(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0152")
    before, at, after = D(2026, 3, 1), D(2026, 3, 31), D(2026, 4, 1)
    with engine.begin() as conn:
        book = Ledger(conn)
        feed = book.one(
            "INSERT INTO connections (provider, status) VALUES ('simplefin', 'active') RETURNING id"
        )
        spent = book.account("food", "category_expense", path="expenses.food", virtual=True)
        plug = book.account(
            "plug",
            "category_expense",
            path="expenses.reconciliation_adjustments",
            virtual=True,
        )
        opening = book.account(
            "opening", "category_income", path="equity.opening_balances", virtual=True
        )
        kept, never, lost, undone = (
            book.account("kept"),
            book.account("never", "cash"),
            book.account("lost", "savings", start=before),
            book.account("undone", "credit_card"),
        )
        fed, loan = book.account("fed", fed=feed), book.account("loan", "loan")

        def spend(account: uuid.UUID, on: date, **columns: Any) -> uuid.UUID:
            return book.row({account: -5, spent: 5}, on, **columns)

        covered = {
            spend(kept, before),
            spend(kept, at),
            spend(kept, before, status="pending"),
        }
        original = spend(kept, before)
        reversal = book.row({kept: 5, spent: -5}, before, reverses=original, stable=original)
        corrected = spend(kept, before, reverses=reversal, stable=original)
        later = {spend(kept, after), spend(kept, after, status="pending")}
        history = spend(kept, before, origin="import")
        check = spend(kept, before, origin="import", status="expected")
        # Left uncleared by its file and posted in Purser since.
        paid = spend(kept, after, origin="import")
        conn.execute(
            sa.text(
                "INSERT INTO events (type, entity_type, entity_id, at, payload_enc)"
                " VALUES ('transaction.posted', 'transaction', :i, now() + interval '1 hour', '')"
            )
            if "payload_enc" in {c["name"] for c in sa.inspect(conn).get_columns("events")}
            else sa.text(
                "INSERT INTO events (type, entity_type, entity_id, at, payload)"
                " VALUES ('transaction.posted', 'transaction', :i, now() + interval '1 hour', '{}')"
            ),
            {"i": paid},
        )
        book.row({kept: 100, opening: -100}, before)
        adjustment = book.row({kept: 5, plug: -5}, at, origin="system")
        book.reconciled(kept, D(2026, 2, 1))
        book.reconciled(kept, at, adjustment)
        # A transfer: only the reconciled account's side is covered.
        transfer = book.row({kept: -20, never: 20}, before)
        unreconciled = spend(never, before)
        # Its adjustment was voided, so the reconcile no longer stands.
        voided = book.row({undone: 5, plug: -5}, at, origin="system")
        back = book.row({undone: -5, plug: 5}, at, reverses=voided)
        book.row({undone: 0, plug: 0}, at, reverses=back)
        book.reconciled(undone, at, voided)
        open_again = spend(undone, before)
        # It had a feed from ``before`` on: what is older counted as cleared.
        older, since = spend(lost, D(2026, 2, 1)), spend(lost, before)
        elsewhere = {spend(fed, before), spend(loan, before)}

    command.upgrade(cfg, "0153")
    with engine.connect() as conn:

        def sides(statement: str) -> set[tuple[uuid.UUID, uuid.UUID]]:
            return {(row[0], row[1]) for row in conn.execute(sa.text(statement))}

        marks = sides("SELECT stable_id, account_id FROM cleared_marks")
        assert marks == {(i, kept) for i in covered | {original, transfer, paid}} | {(older, lost)}
        assert set(
            conn.execute(
                sa.text("SELECT DISTINCT marked_on FROM cleared_marks WHERE account_id = :a"),
                {"a": lost},
            ).scalars()
        ) == {D(2026, 2, 28)}
        opened = sides("SELECT transaction_id, account_id FROM clearing_open")
        listed = {(i, kept) for i in later | {check}}
        listed |= {(transfer, never), (unreconciled, never), (open_again, undone), (since, lost)}
        assert listed <= opened
        assert (history, kept) not in opened and (corrected, kept) in opened
        assert not {account for _, account in opened} & {loan, spent, plug, opening}
        assert {i for i, account in opened if account == fed} <= elsewhere
        # The function opens the sides of what is written from now on.
    with engine.begin() as conn:
        new = Ledger(conn).row({never: -1, loan: 1}, after)
    with engine.connect() as conn:
        assert conn.execute(
            sa.text("SELECT account_id FROM clearing_open WHERE transaction_id = :i"), {"i": new}
        ).scalars().all() == [never]
    command.downgrade(cfg, "0152")
    with engine.begin() as conn:
        left = conn.execute(sa.text("SELECT DISTINCT account_id FROM clearing_open")).scalars()
        assert set(left.all()) <= {fed}
        again = Ledger(conn).row({never: -1, fed: 1}, after)
    with engine.connect() as conn:
        assert conn.execute(
            sa.text("SELECT account_id FROM clearing_open WHERE transaction_id = :i"),
            {"i": again},
        ).scalars().all() == [fed]


def test_twenty_thousand_sides_are_written_at_once(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0152")
    with engine.begin() as conn:
        book = Ledger(conn)
        spent = book.account("food", "category_expense", path="expenses.food", virtual=True)
        account = book.account("kept")
        conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
        conn.execute(
            sa.text(
                "CREATE TEMP TABLE seed ON COMMIT DROP AS"
                " SELECT gen_random_uuid() AS id, i FROM generate_series(1, 20000) i"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO transactions (id, stable_id, date, status, origin)"
                " SELECT id, id, DATE '2026-03-01' - (i / 20)::int, 'posted', 'human' FROM seed"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO postings (transaction_id, account_id, amount, currency)"
                " SELECT id, CAST(:a AS uuid), -1, 'USD' FROM seed"
                " UNION ALL SELECT id, CAST(:c AS uuid), 1, 'USD' FROM seed"
            ),
            {"a": account, "c": spent},
        )
        conn.execute(sa.text("SET LOCAL session_replication_role = origin"))
        book.reconciled(account, D(2026, 3, 31))
    started = time.perf_counter()
    command.upgrade(cfg, "0153")
    took = time.perf_counter() - started
    print(f"migration 0153 on 20,000 sides: {took:.2f} s")
    with engine.connect() as conn:
        for table in ("clearing_open", "cleared_marks"):
            count = conn.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one()
            assert count == 20_000
    assert took < 60  # one statement each, not one per row
