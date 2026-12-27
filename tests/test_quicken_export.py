"""The Quicken exporter database reader (``purser.core.quicken_export``): a
small export-shaped SQLite file built here from SQL, with invented names.

The file holds a split, a transfer whose two sides are dated differently, an
opening balance, a buy, a reinvested dividend, a stock split, a sale and shares
added in kind, so the per-day cash and share counts are known by hand. It also
carries a view and a generated column, as a real export does.
"""

import json
import sqlite3
import uuid
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from purser.core import quicken_export, quicken_mac
from purser.core import quicken_mac_investments as investments
from purser.models import AuditLog

D = Decimal

SCHEMA = """
CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT) STRICT;
CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT UNIQUE, account_type TEXT,
  account_subtype TEXT, is_closed INTEGER, ira_type TEXT, is_tax_deferred INTEGER,
  is_hidden INTEGER) STRICT;
CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT UNIQUE, is_income INTEGER) STRICT;
CREATE TABLE transactions (id INTEGER PRIMARY KEY, account_id INTEGER, transaction_date TEXT,
  amount TEXT, payee TEXT, memo TEXT, number TEXT, category TEXT, transfer_account_id INTEGER,
  transfer_transaction_id INTEGER, cleared TEXT,
  amount_cents INTEGER GENERATED ALWAYS AS (CAST(ROUND(amount * 100) AS INTEGER)) VIRTUAL) STRICT;
CREATE TABLE transaction_splits (id INTEGER PRIMARY KEY, transaction_id INTEGER,
  line_number INTEGER, category TEXT, transfer_account_id INTEGER,
  transfer_transaction_id INTEGER, memo TEXT, amount TEXT) STRICT;
CREATE TABLE securities (id INTEGER PRIMARY KEY, name TEXT, symbol TEXT, security_type TEXT,
  underlying_security_id INTEGER) STRICT;
CREATE TABLE security_prices (security_id INTEGER, price_date TEXT, price TEXT,
  PRIMARY KEY (security_id, price_date)) STRICT, WITHOUT ROWID;
CREATE TABLE investment_transactions (id INTEGER PRIMARY KEY, account_id INTEGER,
  transaction_id INTEGER, register_key INTEGER, transaction_date TEXT, transaction_type TEXT,
  security_id INTEGER, shares TEXT, cash_basis_leg TEXT, cash_remainder_leg TEXT,
  cash_transfer_leg TEXT) STRICT;
CREATE TABLE security_open_lots (account_id INTEGER, security_id INTEGER, shares TEXT) STRICT;
CREATE TABLE investment_position_balance_periods (account_id INTEGER, security_id INTEGER,
  balance_date TEXT, shares TEXT, price TEXT, market_value TEXT) STRICT;
CREATE VIEW unpaired_transfers AS SELECT id FROM transactions WHERE transfer_transaction_id IS NULL;
"""

CHECKING, SAVINGS, BROKERAGE, CARD = 1, 2, 3, 4
FUND = 1


def build(path: Path, *, version: str = "96", open_shares: str = "19.00000000") -> Path:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.execute("INSERT INTO metadata VALUES ('schema_version', ?)", (version,))
    db.executemany(
        "INSERT INTO accounts VALUES (?, ?, ?, ?, ?, NULL, 0, 0)",
        [
            (CHECKING, "Everyday Checking", "Banking", None, 0),
            (SAVINGS, "Pocket Savings", "Banking", "Savings", 0),
            (BROKERAGE, "Sample Brokerage", "Investing", "Brokerage", 0),
            (CARD, "Old Card", "Credit Card", None, 1),
        ],
    )
    db.executemany(
        "INSERT INTO categories (name, is_income) VALUES (?, ?)",
        [("Groceries", 0), ("Home:Repairs", 0), ("Salary", 1), ("Rewards", 1)],
    )
    # id, account, date, amount, payee, category, transfer account, transfer row, cleared
    rows = [
        (
            1,
            CHECKING,
            "2024-01-01",
            "1000.00",
            "Opening Balance",
            "[Everyday Checking]",
            CHECKING,
            None,
            "R",
        ),
        (2, CHECKING, "2024-01-05", "-75.00", "Corner Store", "--Split--", None, None, "c"),
        (3, CHECKING, "2024-01-10", "-200.00", "Move", "[Pocket Savings]", SAVINGS, 4, None),
        (4, SAVINGS, "2024-01-12", "200.00", "Move", "[Everyday Checking]", CHECKING, 3, None),
        (5, CHECKING, "2024-01-15", "500.00", "Acme Payroll", "Salary", None, None, "R"),
        (
            6,
            CHECKING,
            "2024-01-31",
            "-1000.00",
            "To brokerage",
            "[Sample Brokerage]",
            BROKERAGE,
            7,
            None,
        ),
        (
            7,
            BROKERAGE,
            "2024-02-01",
            "1000.00",
            "To brokerage",
            "[Everyday Checking]",
            CHECKING,
            6,
            None,
        ),
        (8, BROKERAGE, "2024-02-02", "-200.00", None, None, None, None, None),
        (9, BROKERAGE, "2024-03-01", "10.00", None, None, None, None, None),
        (10, BROKERAGE, "2024-04-01", "0.00", None, None, None, None, None),
        (11, BROKERAGE, "2024-05-01", "80.00", None, None, None, None, None),
        (12, BROKERAGE, "2024-06-01", "30.00", None, None, None, None, None),
        (13, BROKERAGE, "2024-06-15", "5.00", "Card rewards", "Rewards", None, None, None),
    ]
    db.executemany(
        "INSERT INTO transactions (id, account_id, transaction_date, amount, payee,"
        " category, transfer_account_id, transfer_transaction_id, cleared)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    db.executemany(
        "INSERT INTO transaction_splits (transaction_id, line_number, category, amount, memo)"
        " VALUES (2, ?, ?, ?, ?)",
        [(0, "Groceries", "-50.00", "food"), (1, "Home:Repairs", "-25.00", None)],
    )
    db.execute(
        "INSERT INTO securities VALUES (?, 'Sample Index Fund', 'SIF', 'Mutual Fund', NULL)",
        (FUND,),
    )
    db.executemany(
        "INSERT INTO security_prices VALUES (?, ?, ?)",
        [(FUND, "2024-02-02", "20.00000000"), (FUND, "2024-06-03", "11.50000000")],
    )
    # account row, register key, date, type, shares, basis leg, remainder leg, transfer leg
    trades = [
        (7, 1, "2024-02-01", "XIn", None, "0.00", "0.00", "1000.00"),
        (8, 2, "2024-02-02", "Bought", "10.00000000", "-200.00", "0.00", "0.00"),
        (9, 3, "2024-03-01", "ReinvDiv", "0.50000000", "-10.00", "10.00", "0.00"),
        (10, 4, "2024-04-01", "StkSplit", "2", "0.00", "0.00", "0.00"),
        (11, 5, "2024-05-01", "Sold", "-5.00000000", "60.00", "20.00", "0.00"),
        (12, 6, "2024-06-01", "Added", "3.00000000", "-30.00", "0.00", "30.00"),
    ]
    db.executemany(
        "INSERT INTO investment_transactions (account_id, transaction_id, register_key,"
        " transaction_date, transaction_type, security_id, shares, cash_basis_leg,"
        " cash_remainder_leg, cash_transfer_leg) VALUES (3, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (r, k, d, t, None if t == "XIn" else FUND, s, b, m, x)
            for r, k, d, t, s, b, m, x in trades
        ],
    )
    db.execute("INSERT INTO security_open_lots VALUES (3, ?, ?)", (FUND, open_shares))
    db.commit()
    db.close()
    return path


@pytest.fixture
def export(tmp_path: Path) -> Path:
    return build(tmp_path / "export.sqlite")


def test_register(export: Path) -> None:
    source = quicken_mac.read(export)  # dispatched from the Mac reader
    assert [a.name for a in source.accounts] == [
        "Everyday Checking",
        "Pocket Savings",
        "Sample Brokerage",
        "Old Card",
    ]
    by_name = {a.name: a for a in source.accounts}
    assert by_name["Pocket Savings"].suggested_type == "savings"
    assert by_name["Sample Brokerage"].investment
    assert by_name["Old Card"].closed and by_name["Old Card"].suggested_type == "credit_card"
    assert source.category_kinds["Salary"] == "income"
    assert source.category_kinds["Home:Repairs"] == "expense"

    checking = source.transactions["Everyday Checking"]
    opening, split, out, salary, to_brokerage = checking
    assert opening.kind == "opening" and opening.reconciled and opening.amount == D("1000.00")
    assert [(ln.category, ln.amount) for ln in split.lines] == [
        ("Groceries", D("-50.00")),
        ("Home:Repairs", D("-25.00")),
    ]
    assert split.cleared and not split.reconciled
    assert salary.lines[0].category == "Salary" and salary.reconciled
    # A transfer whose two sides carry different dates keeps the other date.
    assert out.lines[0].transfer_account == "Pocket Savings"
    assert out.lines[0].peer_date == date(2024, 1, 12)
    assert source.transactions["Pocket Savings"][0].lines[0].peer_date == date(2024, 1, 10)
    assert to_brokerage.lines[0].transfer_account == "Sample Brokerage"
    assert source.stats["linked_transfers"] == 3 and source.stats["unlinked_transfers"] == 0
    assert all(t.kind == "investment" for t in source.transactions["Sample Brokerage"])


def test_investments(export: Path) -> None:
    source = investments.read(export)  # dispatched from the Mac reader
    assert [a.name for a in source.accounts] == ["Sample Brokerage"]
    position = source.positions[("Sample Brokerage", "Sample Index Fund")]
    # buy 10, reinvest 0.5, split 2 for 1, sell 5, shares added 3
    assert [(h.on, h.quantity) for h in position.holdings()] == [
        (date(2024, 2, 2), D("10")),
        (date(2024, 3, 1), D("10.5")),
        (date(2024, 4, 1), D("21")),
        (date(2024, 5, 1), D("16")),
        (date(2024, 6, 1), D("19")),
    ]
    assert position.changes[2].ratio == Fraction(2)
    assert position.lots_agree() is True
    assert source.quotes["Sample Index Fund"][-1] == (date(2024, 6, 3), D("11.5"))

    # Cash by day: the reinvested dividend and the shares added in kind net to
    # nothing; the sale brings basis plus gain.
    assert source.cash["Sample Brokerage"] == [
        (date(2024, 2, 1), D("1000.00")),
        (date(2024, 2, 2), D("-200.00")),
        (date(2024, 5, 1), D("80.00")),
        (date(2024, 6, 15), D("5.00")),
    ]
    assert source.cash["Everyday Checking"][-1] == (date(2024, 1, 31), D("-1000.00"))
    lines = source.cash_lines["Sample Brokerage"]
    income = [ln for ln in lines if ln.reinvested]
    assert len(income) == 1 and income[0].amount == D("10.00")
    transfer = next(ln for ln in lines if ln.kind == investments.REGISTER_TRANSFER)
    assert (transfer.peer, transfer.peer_on) == ("Everyday Checking", date(2024, 1, 31))
    assert [ln.category for ln in lines if ln.kind == investments.CASH_ROW] == ["Rewards"]
    assert sum((ln.amount for ln in lines), D(0)) == D("885.00")


def test_lots_disagree(tmp_path: Path) -> None:
    source = investments.read(build(tmp_path / "lots.sqlite", open_shares="18.00000000"))
    assert source.positions[("Sample Brokerage", "Sample Index Fund")].lots_agree() is False


def test_unsupported_schema_version(tmp_path: Path) -> None:
    path = build(tmp_path / "future.sqlite", version="999")
    for reader in (quicken_mac.read, investments.read):
        with pytest.raises(quicken_mac.QuickenFileError) as caught:
            reader(path)
        assert caught.value.code == "unsupported_schema"
        assert "999" in str(caught.value)


def test_missing_column_names_it(tmp_path: Path) -> None:
    path = build(tmp_path / "old.sqlite")
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE security_open_lots DROP COLUMN shares")
    db.commit()
    db.close()
    with pytest.raises(quicken_mac.QuickenFileError, match=r"security_open_lots\.shares"):
        quicken_export.read(path)


def test_a_view_is_never_read(tmp_path: Path) -> None:
    """The authorizer stays on for the export's own views: a name the reader
    uses that is a view is refused, not read."""
    path = build(tmp_path / "disguised.sqlite")
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE security_prices RENAME TO real_prices")
    db.execute("CREATE VIEW security_prices AS SELECT * FROM real_prices")
    db.commit()
    db.close()
    with pytest.raises(quicken_mac.QuickenFileError):
        quicken_export.read(path)


def test_a_generated_column_it_reads_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "generated.sqlite"
    build(path)
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE security_open_lots DROP COLUMN shares")
    db.execute("ALTER TABLE security_open_lots ADD COLUMN shares TEXT AS ('1') VIRTUAL")
    db.commit()
    db.close()
    with pytest.raises(quicken_mac.QuickenFileError, match="computed"):
        quicken_export.read(path)


def _change(path: Path, *statements: str) -> Path:
    db = sqlite3.connect(path)
    for statement in statements:
        db.execute(statement)
    db.commit()
    db.close()
    return path


def test_metadata_without_key_and_value_is_unsupported(tmp_path: Path) -> None:
    path = _change(
        build(tmp_path / "meta.sqlite"),
        "DROP TABLE metadata",
        "CREATE TABLE metadata (name TEXT, data TEXT)",
    )
    with pytest.raises(quicken_mac.QuickenFileError) as caught:
        quicken_export.read(path)
    assert caught.value.code == "unsupported_schema"
    assert "metadata.key" in str(caught.value)


def test_a_file_with_views_and_a_metadata_table_is_not_taken_for_an_export(
    tmp_path: Path,
) -> None:
    path = tmp_path / "other.sqlite"
    _change(
        path,
        "CREATE TABLE metadata (name TEXT, data TEXT)",
        "CREATE VIEW v AS SELECT name FROM metadata",
    )
    with pytest.raises(quicken_mac.QuickenFileError) as caught:
        quicken_mac.read(path)
    assert not caught.value.exporter_database
    assert "no such column" not in str(caught.value)


def test_an_export_without_views_is_read_as_an_export(tmp_path: Path) -> None:
    path = _change(build(tmp_path / "plain.sqlite"), "DROP VIEW unpaired_transfers")
    assert "Pocket Savings" in {a.name for a in quicken_mac.read(path).accounts}
    assert investments.read(path).positions
    other = tmp_path / "other.sqlite"
    _change(other, "CREATE TABLE metadata (name TEXT, data TEXT)")
    with pytest.raises(quicken_mac.QuickenFileError) as caught:
        quicken_mac.read(other)
    assert not caught.value.exporter_database


def test_investment_rows_in_a_banking_account_make_it_an_investment_account(
    tmp_path: Path,
) -> None:
    path = _change(
        build(tmp_path / "odd.sqlite"),
        "INSERT INTO investment_transactions (account_id, transaction_id, register_key,"
        " transaction_date, transaction_type, security_id, shares, cash_basis_leg,"
        " cash_remainder_leg, cash_transfer_leg)"
        " VALUES (2, NULL, 1, '2024-07-01', 'Bought', 1, '1.00000000', '-5.00', '0.00', '0.00')",
    )
    file = investments.read(path)
    assert "Pocket Savings" in {a.name for a in file.accounts}
    assert file.cash["Pocket Savings"][-1] == (date(2024, 7, 1), D("-5.00"))
    assert quicken_mac.read(path).accounts[1].investment


def test_a_null_cash_leg_loses_the_cash_not_the_shares(tmp_path: Path) -> None:
    path = _change(
        build(tmp_path / "null.sqlite"),
        "UPDATE investment_transactions SET cash_basis_leg = NULL WHERE register_key = 2",
        "UPDATE investment_transactions SET cash_transfer_leg = NULL WHERE register_key = 6",
    )
    source = investments.read(path)
    assert source.stats["unreadable_rows"] == 2
    held = source.positions[("Sample Brokerage", "Sample Index Fund")].holdings()
    assert [h.quantity for h in held] == [D("10"), D("10.5"), D("21"), D("16"), D("19")]
    # The bought row's cash (-200) and the added shares' cash are not read.
    assert (date(2024, 2, 2), D("-200.00")) not in source.cash["Sample Brokerage"]


def test_positions_price_a_security_the_file_does_not_quote(tmp_path: Path) -> None:
    """A security with no close, or none yet, takes the price its position
    periods carry; a close already in effect is not repeated, a real close is
    never replaced, and of two accounts one day the larger position's price
    wins."""
    path = _change(
        build(tmp_path / "periods.sqlite"),
        "INSERT INTO securities VALUES (2, 'Plan Fund', NULL, 'Other', NULL)",
        "INSERT INTO investment_position_balance_periods VALUES"
        " (3, 2, '2024-01-01', '100.0', '0.30000000', '30.00'),"
        " (3, 2, '2024-02-01', '100.0', '1.00000000', '100.00'),"
        " (3, 2, '2024-03-01', '100.0', '1.00000000', '100.00'),"
        " (3, 2, '2024-04-01', '0.0', '1.00000000', '0.00'),"
        " (3, 2, '2024-05-01', '100.0', NULL, '0.00'),"
        " (4, 2, '2024-02-01', '1.0', '2.00000000', '2.00'),"
        # Sample Index Fund: 20.00 is its close of 2024-02-02, carried to the 20th.
        " (3, 1, '2024-02-02', '10.0', '20.00000000', '200.00'),"
        " (3, 1, '2024-02-20', '10.0', '20.00000000', '200.00'),"
        " (3, 1, '2024-06-03', '10.0', '99.00000000', '990.00')",
    )
    quotes = investments.read(path).quotes
    assert quotes["Plan Fund"] == [
        (date(2024, 1, 1), D("0.3")),
        (date(2024, 2, 1), D("1")),
    ]
    assert quotes["Sample Index Fund"] == [
        (date(2024, 2, 2), D("20")),
        (date(2024, 6, 3), D("11.5")),
    ]


def test_account_names_are_unique(tmp_path: Path) -> None:
    path = _change(
        build(tmp_path / "names.sqlite"),
        "UPDATE accounts SET name = ' Everyday Checking' WHERE id = 4",
        "INSERT INTO accounts VALUES (5, 'Everyday Checking ', 'Banking', NULL, 0, NULL, 0, 0)",
    )
    file = quicken_mac.read(path)
    names = [a.name for a in file.accounts]
    assert len(set(names)) == len(names) == 5
    assert file.stats["duplicate_account_names"] == 2


def test_in_kind_and_short_actions(tmp_path: Path) -> None:
    kinds = {
        "Grant": investments.ADD_SHARES,
        "Expire": investments.REMOVE_SHARES,
        "ExercisX": investments.REMOVE_SHARES,
        "CvrShrt": investments.BUY,
        "CvrShrtX": investments.BUY,
        "ShtSellX": investments.SELL,
    }
    for number, (kind, action) in enumerate(kinds.items(), 10):
        path = _change(
            build(tmp_path / f"{kind}.sqlite"),
            "INSERT INTO investment_transactions (account_id, transaction_id, register_key,"
            " transaction_date, transaction_type, security_id, shares, cash_basis_leg,"
            " cash_remainder_leg, cash_transfer_leg)"
            f" VALUES (3, NULL, {number}, '2024-07-01', '{kind}', 1, '1.00000000', '0', '0', '0')",
        )
        file = investments.read(path)
        assert file.stats["unknown_action_rows"] == 0
        change = file.positions[("Sample Brokerage", "Sample Index Fund")].changes[-1]
        assert change.action == action


def test_only_an_espp_follows_its_underlying_splits(tmp_path: Path) -> None:
    path = _change(
        build(tmp_path / "espp.sqlite"),
        "INSERT INTO securities VALUES (2, 'Sample Plan Shares', 'SPS', 'ESPP', 1)",
        "INSERT INTO securities VALUES (3, 'Sample Option', NULL, 'Emp. Stock Opt.', 1)",
        "INSERT INTO investment_transactions (account_id, transaction_id, register_key,"
        " transaction_date, transaction_type, security_id, shares, cash_basis_leg,"
        " cash_remainder_leg, cash_transfer_leg)"
        " SELECT 3, NULL, 20 + s, '2024-03-15', 'Added', s, '4.00000000', '0', '0', '0'"
        " FROM (SELECT 2 AS s UNION SELECT 3)",
    )
    file = investments.read(path)
    espp = file.positions[("Sample Brokerage", "Sample Plan Shares")]
    option = file.positions[("Sample Brokerage", "Sample Option")]
    assert [c.action for c in espp.changes] == [investments.ADD_SHARES, investments.SPLIT]
    assert [c.action for c in option.changes] == [investments.ADD_SHARES]


def test_standalone_reaches_the_exporter_reader(tmp_path: Path) -> None:
    path = build(tmp_path / "wal.sqlite")
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.close()
    assert "wal_standalone" in quicken_mac.read(path, standalone=True).notes
    assert "wal_standalone" in investments.read(path, standalone=True).notes
    assert "wal_standalone" not in quicken_mac.read(path).notes


def test_a_split_ratio_keeps_its_full_precision(tmp_path: Path) -> None:
    third = "0.3333333333333333"
    path = _change(
        build(tmp_path / "third.sqlite"),
        f"UPDATE investment_transactions SET shares = '{third}'"
        " WHERE transaction_type = 'StkSplit'",
    )
    position = investments.read(path).positions[("Sample Brokerage", "Sample Index Fund")]
    change = position.changes[2]
    assert change.ratio == Fraction(Decimal(third))


def test_an_espp_replays_the_underlying_split_in_the_registers_order(tmp_path: Path) -> None:
    rows = ", ".join(
        f"(3, NULL, {key}, '2024-04-01', 'Added', 2, '4.00000000', '0', '0', '0')"
        for key in (3, 9)  # the split is key 4: one add comes before it, one after
    )
    path = _change(
        build(tmp_path / "espp.sqlite"),
        "INSERT INTO securities VALUES (2, 'Sample Plan Shares', 'SPS', 'ESPP', 1)",
        "INSERT INTO investment_transactions (account_id, transaction_id, register_key,"
        " transaction_date, transaction_type, security_id, shares, cash_basis_leg,"
        f" cash_remainder_leg, cash_transfer_leg) VALUES {rows}",
    )
    espp = investments.read(path).positions[("Sample Brokerage", "Sample Plan Shares")]
    assert [(h.on, h.quantity) for h in espp.holdings()] == [(date(2024, 4, 1), D("12"))]


def test_several_lines_to_one_account_link_to_its_one_row(tmp_path: Path) -> None:
    path = _change(
        build(tmp_path / "fan.sqlite"),
        # A split row with two lines to savings, and one savings row for both.
        "INSERT INTO transactions (id, account_id, transaction_date, amount, payee, category,"
        " transfer_account_id, transfer_transaction_id)"
        " VALUES (20, 1, '2024-02-10', '-300.00', 'Plan', '--Split--', NULL, NULL),"
        " (21, 2, '2024-02-10', '300.00', 'Plan', '[Everyday Checking]', 1, 20)",
        "INSERT INTO transaction_splits (transaction_id, line_number, category,"
        " transfer_account_id, memo, amount)"
        " VALUES (20, 0, '[Pocket Savings]', 2, 'one', '-100.00'),"
        " (20, 1, '[Pocket Savings]', 2, 'two', '-200.00'),"
        " (20, 2, 'Groceries', NULL, NULL, '0.00')",
        # The same toward the brokerage, whose side is an investment row.
        "INSERT INTO transactions (id, account_id, transaction_date, amount, payee, category,"
        " transfer_account_id, transfer_transaction_id)"
        " VALUES (22, 1, '2024-02-12', '-70.00', 'Plan', '--Split--', NULL, NULL),"
        " (23, 3, '2024-02-12', '70.00', 'Plan', '[Everyday Checking]', 1, 22)",
        "INSERT INTO transaction_splits (transaction_id, line_number, category,"
        " transfer_account_id, memo, amount)"
        " VALUES (22, 0, '[Sample Brokerage]', 3, NULL, '-30.00'),"
        " (22, 1, '[Sample Brokerage]', 3, NULL, '-40.00')",
        "INSERT INTO investment_transactions (account_id, transaction_id, register_key,"
        " transaction_date, transaction_type, security_id, shares, cash_basis_leg,"
        " cash_remainder_leg, cash_transfer_leg)"
        " VALUES (3, 23, 20, '2024-02-12', 'XIn', NULL, NULL, '0', '0', '70.00')",
    )
    source = quicken_mac.read(path)
    assert source.stats["unlinked_transfers"] == 0
    assert source.stats["amount_mismatches"] == 0
    savings = next(t for t in source.transactions["Pocket Savings"] if t.amount == D("300.00"))
    assert [(ln.amount, ln.transfer_account, ln.memo) for ln in savings.lines] == [
        (D("100.00"), "Everyday Checking", "one"),
        (D("200.00"), "Everyday Checking", "two"),
    ]
    split = next(t for t in source.transactions["Everyday Checking"] if t.amount == D("-300.00"))
    assert [ln.transfer_account for ln in split.lines[:2]] == ["Pocket Savings"] * 2
    cash = [
        ln
        for ln in investments.read(path).cash_lines["Sample Brokerage"]
        if ln.on == date(2024, 2, 12)
    ]
    assert [(ln.amount, ln.peer) for ln in cash] == [
        (D("30.00"), "Everyday Checking"),
        (D("40.00"), "Everyday Checking"),
    ]


def test_quicken_internal_categories_keep_their_name_without_the_underscore(
    tmp_path: Path,
) -> None:
    # Row 5 (checking, +500) and row 13 (brokerage cash row, +5) take internal
    # names; "Rewards" exists as well as "_Rewards", so the internal one must
    # not collapse into it.
    path = _change(
        build(tmp_path / "internal.sqlite"),
        "INSERT INTO categories (name, is_income) VALUES ('_401EmployerContrib', 1)",
        "INSERT INTO categories (name, is_income) VALUES ('_Rewards', 1)",
        "UPDATE transactions SET category = '_401EmployerContrib' WHERE id = 5",
        "UPDATE transactions SET category = '_Rewards' WHERE id = 13",
        "UPDATE transaction_splits SET category = '_Rewards' WHERE category = 'Groceries'",
    )
    source = quicken_mac.read(path)
    assert source.category_kinds["401EmployerContrib"] == "income"
    assert source.category_kinds["Rewards"] == "income"
    assert source.category_kinds["Rewards (internal)"] == "income"
    assert not [k for k in source.category_kinds if k.startswith("_")]
    checking = source.transactions["Everyday Checking"]
    assert checking[3].lines[0].category == "401EmployerContrib"
    assert checking[1].lines[0].category == "Rewards (internal)"
    lines = investments.read(path).cash_lines["Sample Brokerage"]
    assert [ln.category for ln in lines if ln.kind == investments.CASH_ROW] == [
        "Rewards (internal)"
    ]
    # Still not categories: the split placeholder and a transfer's account name.
    assert checking[1].lines[0].category != "--Split--"
    assert checking[2].lines[0].category is None


def test_investment_income_takes_quickens_category_from_its_action(tmp_path: Path) -> None:
    # Row 9 is a ReinvDiv with no category: Quicken files it under _DivInc.
    path = _change(
        build(tmp_path / "divinc.sqlite"),
        "INSERT INTO categories (name, is_income) VALUES ('_DivInc', 1)",
    )
    lines = investments.read(path).cash_lines["Sample Brokerage"]
    income = [ln for ln in lines if ln.kind == investments.CASH_INCOME]
    assert [(ln.amount, ln.category) for ln in income] == [(Decimal("10.00"), "DivInc")]
    assert quicken_mac.read(path).category_kinds["DivInc"] == "income"
    # A category on the row itself wins.
    path = _change(path, "UPDATE transactions SET category = 'Groceries' WHERE id = 9")
    lines = investments.read(path).cash_lines["Sample Brokerage"]
    assert [ln.category for ln in lines if ln.kind == investments.CASH_INCOME] == ["Groceries"]


# Investment accounts: name, subtype, ira_type, is_tax_deferred, then the kind
# and the tax treatment the export's own rules give it (None: the kind's own).
KINDS = [
    ("Sample Roth 401k", "401(k)", None, 0, "roth_401k", None),
    ("Sample Plan 401k", "401(k)", None, 0, "401k", None),
    ("Sample Roth IRA", "IRA", "Roth", 0, "roth_ira", None),
    ("Sample Trad IRA", "IRA", "Traditional", 0, "traditional_ira", None),
    # The export's ira_type wins over a name that says otherwise.
    ("Sample Roth Rollover", "IRA", "Traditional", 0, "traditional_ira", None),
    ("Sample Roth Conversion", "IRA", "Unspecified", 0, "roth_ira", None),
    ("Sample Roth Unknown", "IRA", None, 0, "roth_ira", None),
    ("Sample Rollover IRA", "IRA", "Unspecified", 0, "traditional_ira", None),
    ("Sample Old IRA", "IRA", None, 0, "traditional_ira", None),
    ("Sample HSA", "Brokerage", None, 1, "hsa", None),
    ("Sample Deferred Plan", "Brokerage", None, 1, "other", "tax_deferred"),
    ("Sample ESPP", "Brokerage", None, 0, "stock_plan", None),
    ("Sample Stock Options", "Brokerage", None, 0, "stock_plan", None),
    ("Sample RSU Grants", "Brokerage", None, 0, "stock_plan", None),
    ("Sample Stock Plan Shares", "Brokerage", None, 0, "stock_plan", None),
    ("Sample Joint Brokerage", "Brokerage", None, 0, "brokerage", None),
    ("Sample Untyped", None, None, 0, "brokerage", None),
]


# The group and tax type each kind fills (DESIGN.md "Account kinds and groups").
GROUPS = {
    "brokerage": ("brokerage", "taxable"),
    "stock_plan": ("brokerage", "taxable"),
    "traditional_ira": ("retirement", "tax_deferred"),
    "401k": ("retirement", "tax_deferred"),
    "roth_ira": ("retirement", "tax_free"),
    "roth_401k": ("retirement", "tax_free"),
    "hsa": ("other", "tax_free"),
    "other": ("other", "taxable"),
}


def with_kinds(path: Path) -> Path:
    db = sqlite3.connect(path)
    db.executemany(
        "INSERT INTO accounts VALUES (?, ?, 'Investing', ?, 0, ?, ?, 0)",
        [(100 + i, n, sub, ira, deferred) for i, (n, sub, ira, deferred, *_) in enumerate(KINDS)],
    )
    db.commit()
    db.close()
    return path


def test_an_investment_accounts_kind_comes_from_its_subtype_ira_type_and_tax_status(
    tmp_path: Path,
) -> None:
    path = with_kinds(build(tmp_path / "kinds.sqlite"))
    want = {n: (kind, tax) for n, _, _, _, kind, tax in KINDS}
    register = {a.name: a for a in quicken_mac.read(path).accounts}
    half = {a.name: a for a in investments.read(path).accounts}
    for name, expected in want.items():
        for account in (register[name], half[name]):
            assert (account.investment_kind, account.tax_treatment) == expected, name
    # A bank account has no kind; the brokerage of the base export is a plain one.
    assert register["Everyday Checking"].investment_kind is None
    assert half["Sample Brokerage"].investment_kind == "brokerage"
    assert half["Sample Brokerage"].tax_treatment is None


def test_an_export_without_ira_type_is_refused(tmp_path: Path) -> None:
    path = build(tmp_path / "old.sqlite")
    _change(path, "ALTER TABLE accounts DROP COLUMN ira_type")
    with pytest.raises(quicken_mac.QuickenFileError, match=r"accounts\.ira_type"):
        quicken_export.read(path)


def kinds_of(client: TestClient) -> dict[str, tuple[str | None, str | None, str | None]]:
    rows = client.get("/accounts").json()
    return {
        r["name"]: (r["investment_kind"], r["investment_group"], r["tax_treatment"]) for r in rows
    }


def test_an_import_creates_investment_accounts_with_the_files_kinds(
    admin_client: TestClient, tmp_path: Path
) -> None:
    path = with_kinds(build(tmp_path / "kinds.sqlite"))
    names = [n for n, *_ in KINDS]
    existing = admin_client.post(
        "/accounts", json={"name": "Existing Roth", "type": "brokerage", "path": "assets.roth"}
    )
    assert existing.status_code == 201, existing.text
    request: dict[str, Any] = {
        "account_map": {
            **dict.fromkeys(
                ("Everyday Checking", "Pocket Savings", "Old Card", "Sample Brokerage")
            ),
            **{n: {"create": {}} for n in names if n not in ("Sample Roth IRA", "Sample HSA")},
            "Sample Roth IRA": "assets.roth",  # mapped: left alone
            # A person's own kind wins, and takes its own group and tax type.
            "Sample HSA": {"create": {"investment_kind": "529"}},
        }
    }

    def upload(preview: bool) -> Any:
        with path.open("rb") as handle:
            return admin_client.post(
                "/import/quicken/preview" if preview else "/import/quicken",
                files={"file": ("data", handle, "application/octet-stream")},
                data={"request": json.dumps(request)},
            )

    preview = upload(True)
    assert preview.status_code == 200, preview.text
    will = {a["name"]: a["will_create"] for a in preview.json()["accounts"]}
    assert will["Sample Plan 401k"]["investment_kind"] == "401k"
    assert will["Sample HSA"]["investment_kind"] == "529"
    assert will["Sample Roth IRA"] is None
    done = upload(False)
    assert done.status_code == 200, done.text

    got = kinds_of(admin_client)
    for name, _, _, _, kind, tax in KINDS:
        if name in ("Sample Roth IRA", "Sample HSA"):
            continue
        group, default_tax = GROUPS[kind]
        assert got[name] == (kind, group, tax or default_tax), name
    assert got["Sample HSA"] == ("529", "other", "tax_free")
    assert got["Existing Roth"] == ("brokerage", "brokerage", "taxable")


def test_the_suggested_request_creates_an_investment_account_with_its_kind(
    admin_client: TestClient, tmp_path: Path
) -> None:
    path = _change(
        build(tmp_path / "kinds.sqlite"),
        "UPDATE accounts SET account_subtype = 'IRA', ira_type = 'Roth' WHERE id = 3",
    )
    with path.open("rb") as handle:
        preview = admin_client.post(
            "/import/quicken/preview",
            files={"file": ("data", handle, "application/octet-stream")},
            data={"request": json.dumps({"investments": {}})},
        )
    assert preview.status_code == 200, preview.text
    create = preview.json()["suggested_request"]["account_map"]["Sample Brokerage"]["create"]
    assert create["investment_kind"] == "roth_ira"
    accounts = {a["file_account"]: a for a in preview.json()["investments"]["accounts"]}
    assert accounts["Sample Brokerage"]["investment_kind"] == "roth_ira"


def test_an_accounts_hidden_flag_is_read(tmp_path: Path) -> None:
    path = _change(
        build(tmp_path / "hidden.sqlite"),
        "UPDATE accounts SET is_hidden = 1 WHERE id IN (2, 3, 4)",
    )
    register = {a.name: a.hidden for a in quicken_mac.read(path).accounts}
    half = {a.name: a.hidden for a in investments.read(path).accounts}
    assert register == {
        "Everyday Checking": False,
        "Pocket Savings": True,
        "Sample Brokerage": True,
        "Old Card": True,
    }
    assert half == {"Sample Brokerage": True}
    assert not any(a.hidden for a in quicken_mac.read(build(tmp_path / "plain.sqlite")).accounts)


def test_an_export_without_is_hidden_is_refused(tmp_path: Path) -> None:
    path = build(tmp_path / "old.sqlite")
    _change(path, "ALTER TABLE accounts DROP COLUMN is_hidden")
    with pytest.raises(quicken_mac.QuickenFileError, match=r"accounts\.is_hidden"):
        quicken_export.read(path)


def _upload(client: TestClient, url: str, path: Path, request: dict[str, Any]) -> Any:
    with path.open("rb") as handle:
        return client.post(
            url,
            files={"file": ("data", handle, "application/octet-stream")},
            data={"request": json.dumps(request)},
        )


def _accounts(client: TestClient) -> dict[str, dict[str, Any]]:
    rows = client.get("/accounts", params={"include_hidden": True, "include_closed": True})
    return {r["name"]: r for r in rows.json()}


def test_an_import_hides_the_accounts_it_creates_that_the_file_hides(
    admin_client: TestClient, migrated_engine: Engine, tmp_path: Path
) -> None:
    path = _change(
        build(tmp_path / "hidden.sqlite"),
        # All four are hidden in the file; the card is closed too.
        "UPDATE accounts SET is_hidden = 1",
    )
    mapped = admin_client.post(
        "/accounts", json={"name": "Mine", "type": "savings", "path": "assets.mine"}
    )
    assert mapped.status_code == 201, mapped.text
    request: dict[str, Any] = {
        "close_closed": True,
        "account_map": {
            "Everyday Checking": {"create": {"hidden": False}},  # a person's override
            "Pocket Savings": "assets.mine",  # mapped: its own state stays
            "Sample Brokerage": {"create": {}},
            "Old Card": {"create": {}},
        },
    }
    preview = _upload(admin_client, "/import/quicken/preview", path, request)
    assert preview.status_code == 200, preview.text
    will = {a["name"]: a["will_create"] for a in preview.json()["accounts"]}
    assert will["Everyday Checking"]["hidden"] is False
    assert will["Old Card"]["hidden"] is True
    assert will["Sample Brokerage"]["hidden"] is True
    assert will["Pocket Savings"] is None
    done = _upload(admin_client, "/import/quicken", path, request)
    assert done.status_code == 200, done.text

    got = _accounts(admin_client)
    assert got["Mine"]["hidden_at"] is None
    assert got["Everyday Checking"]["hidden_at"] is None
    assert got["Sample Brokerage"]["hidden_at"] is not None
    # Closed, and hidden too.
    assert got["Old Card"]["closed_at"] is not None
    assert got["Old Card"]["hidden_at"] is not None
    assert "Sample Brokerage" not in {r["name"] for r in admin_client.get("/accounts").json()}
    # Audited as a person's hide is: an `account.update` that sets hidden_at.
    with Session(migrated_engine) as session:
        rows = session.scalars(
            select(AuditLog).where(
                AuditLog.action == "account.update",
                AuditLog.entity_id == uuid.UUID(got["Old Card"]["id"]),
            )
        ).all()
    assert [r.before_after["after"]["hidden_at"] is not None for r in rows] == [True]


def test_the_suggested_request_keeps_a_hidden_override(
    admin_client: TestClient, tmp_path: Path
) -> None:
    path = _change(build(tmp_path / "hidden.sqlite"), "UPDATE accounts SET is_hidden = 1")
    request: dict[str, Any] = {
        "account_map": {"Pocket Savings": {"create": {"hidden": False}}},
        "investments": {},
    }
    preview = _upload(admin_client, "/import/quicken/preview", path, request)
    assert preview.status_code == 200, preview.text
    suggested = preview.json()["suggested_request"]["account_map"]
    assert suggested["Pocket Savings"]["create"]["hidden"] is False
    assert suggested["Sample Brokerage"]["create"]["hidden"] is True
    accounts = {a["file_account"]: a for a in preview.json()["investments"]["accounts"]}
    assert accounts["Sample Brokerage"]["hidden"] is True


@pytest.mark.parametrize(("override", "hidden"), [(None, True), (True, True), (False, False)])
def test_an_investments_only_import_hides_the_account_it_creates(
    admin_client: TestClient, tmp_path: Path, override: bool | None, hidden: bool
) -> None:
    path = _change(
        build(tmp_path / "hidden.sqlite"), "UPDATE accounts SET is_hidden = 1 WHERE id = 3"
    )
    create: dict[str, Any] = {"path": "assets.plan"}
    if override is not None:
        create["hidden"] = override
    request = {"account_map": {"Sample Brokerage": {"create": create}}}
    preview = _upload(admin_client, "/import/quicken/investments/preview", path, request)
    assert preview.status_code == 200, preview.text
    plan = {a["file_account"]: a for a in preview.json()["accounts"]}["Sample Brokerage"]
    assert plan["plan"]["will_create"]["hidden"] is hidden
    done = _upload(admin_client, "/import/quicken/investments", path, request)
    assert done.status_code == 200, done.text
    assert (_accounts(admin_client)["Sample Brokerage"]["hidden_at"] is not None) is hidden


MORTGAGE, BOAT, ODD, PLAIN_LOAN, FUTURE = 5, 6, 7, 8, 9
LOAN_SCHEMA = """
CREATE TABLE loans (id INTEGER PRIMARY KEY, account_id INTEGER, lender TEXT,
  original_balance_cents INTEGER, original_years INTEGER, original_length REAL,
  length_unit TEXT, payments_per_year INTEGER, opening_date TEXT, payment_kind TEXT,
  pay_from_account_id INTEGER, compounding_period TEXT, interest_category_id INTEGER) STRICT;
CREATE TABLE loan_rate_changes (record_qid INTEGER PRIMARY KEY, loan_id INTEGER,
  effective_date TEXT, rate_percent TEXT, payment_cents INTEGER) STRICT;
"""


def with_loans(path: Path) -> Path:
    """Five loan accounts: a 30-year loan with a repeated, an earlier and two
    later rates; a 60-month biweekly one with one rate; one in a unit Purser has
    no term for; one with no rate row; one that starts on the last ledger day."""
    db = sqlite3.connect(path)
    db.executescript(LOAN_SCHEMA)
    db.executemany(
        "INSERT INTO accounts VALUES (?, ?, 'Loan', NULL, 0, NULL, 0, 0)",
        [
            (MORTGAGE, "Sample Mortgage"),
            (BOAT, "Sample Boat Loan"),
            (ODD, "Sample Weekly Loan"),
            (PLAIN_LOAN, "Sample Plain Loan"),
            (FUTURE, "Sample Late Loan"),
        ],
    )
    db.executemany(
        "INSERT INTO loans VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, NULL, ?, NULL)",
        [
            (
                1,
                MORTGAGE,
                "Invented Savings Bank",
                25000000,
                30,
                "years",
                12,
                "2020-03-01",
                "daily",
            ),
            (2, BOAT, "Invented Credit Union", 1800000, 60, "months", 26, "2022-06-15", "weekly"),
            (3, ODD, "Invented Lender", 500000, 3, "weeks", 52, "2022-01-01", "monthly"),
            (4, PLAIN_LOAN, "Invented Lender", 500000, 5, "years", 12, "2022-01-01", "monthly"),
            (5, FUTURE, "Invented Lender", 500000, 5, "years", 12, "2100-12-31", "monthly"),
        ],
    )
    db.executemany(
        "INSERT INTO loan_rate_changes VALUES (?, ?, ?, ?, ?)",
        [
            (10, 1, "2019-12-01", "5.00", 100000),  # before the start: folds into the first
            (11, 1, "2020-03-01", "4.50", 126650),  # on the start: the one in force
            (12, 1, "2023-03-01", "6.00", 130000),
            (13, 1, "2023-03-01", "6.25", 131000),  # same date, later record: wins
            (14, 1, "2024-03-01", "5.12346", None),
            (20, 2, "2022-06-15", "7.5", 0),
            (30, 3, "2022-01-01", "3.0", 1000),
            (50, 5, "2100-12-31", "4.0", 1000),
        ],
    )
    db.commit()
    db.close()
    return path


def test_a_loans_terms_are_read(tmp_path: Path) -> None:
    accounts = {
        a.name: a.loan for a in quicken_mac.read(with_loans(build(tmp_path / "l.sqlite"))).accounts
    }
    mortgage = accounts["Sample Mortgage"]
    assert mortgage is not None
    assert (mortgage.original_amount, mortgage.started_on) == (D(250000), date(2020, 3, 1))
    assert (mortgage.term_months, mortgage.payment_frequency) == (360, "monthly")
    assert mortgage.interest_method == "daily_simple"
    assert (mortgage.initial.annual_rate, mortgage.initial.payment) == (D("4.5"), D("1266.50"))
    assert [(r.effective_on, r.annual_rate, r.payment) for r in mortgage.later] == [
        (date(2023, 3, 1), D("6.25"), D("1310")),
        (date(2024, 3, 1), D("5.1235"), None),  # a rate keeps four places
    ]
    boat = accounts["Sample Boat Loan"]
    assert boat is not None
    assert (boat.original_amount, boat.term_months, boat.payment_frequency) == (
        D(18000),
        60,
        "biweekly",
    )
    assert boat.interest_method is None  # an unknown compounding takes Purser's default
    assert boat.initial.payment is None  # a zero payment is none given
    assert boat.later == ()
    # No rate row, or a length unit Purser has no term for: no terms.
    assert accounts["Sample Plain Loan"] is None
    assert accounts["Sample Weekly Loan"] is None
    # Not a loan row: none, whatever the type.
    assert accounts["Everyday Checking"] is None


def test_a_rate_after_the_start_is_not_the_initial_one(tmp_path: Path) -> None:
    path = with_loans(build(tmp_path / "l.sqlite"))
    _change(path, "DELETE FROM loan_rate_changes WHERE loan_id = 1 AND record_qid < 12")
    mortgage = {a.name: a.loan for a in quicken_mac.read(path).accounts}["Sample Mortgage"]
    assert mortgage is not None
    # The earliest rate is the loan's own even though it is dated after the start.
    assert mortgage.initial.effective_on == date(2023, 3, 1)
    assert [r.effective_on for r in mortgage.later] == [date(2024, 3, 1)]


@pytest.mark.parametrize(
    "drop",
    [
        "DROP TABLE loans",
        "DROP TABLE loan_rate_changes",
        "ALTER TABLE loans DROP COLUMN account_id",
    ],
)
def test_an_export_without_the_loan_tables_reads_without_terms(tmp_path: Path, drop: str) -> None:
    path = _change(with_loans(build(tmp_path / "l.sqlite")), drop)
    assert not any(a.loan for a in quicken_mac.read(path).accounts)
    assert not any(a.loan for a in quicken_mac.read(build(tmp_path / "old.sqlite")).accounts)


def _loan_map(**given: Any) -> dict[str, Any]:
    """Every file account left out but the ones given."""
    names = ["Everyday Checking", "Pocket Savings", "Sample Brokerage", "Old Card"]
    names += ["Sample Mortgage", "Sample Boat Loan", "Sample Weekly Loan"]
    names += ["Sample Plain Loan", "Sample Late Loan"]
    return {"account_map": {name: given.get(name) for name in names}}


def _terms(client: TestClient, account: dict[str, Any]) -> Any:
    return client.get(f"/accounts/{account['id']}/loan-terms")


def test_an_import_sets_the_terms_of_the_loans_it_creates(
    admin_client: TestClient, tmp_path: Path
) -> None:
    path = with_loans(build(tmp_path / "l.sqlite"))
    mapped = admin_client.post(
        "/accounts", json={"name": "Mine", "type": "loan", "path": "liabilities.mine"}
    )
    assert mapped.status_code == 201, mapped.text
    request = _loan_map(
        **{
            "Sample Mortgage": {"create": {}},
            "Sample Boat Loan": {"create": {"type": "checking"}},  # not a loan: no terms
            "Sample Plain Loan": {"create": {}},
            "Sample Late Loan": {"create": {}},
        }
    )
    done = _upload(admin_client, "/import/quicken", path, request)
    assert done.status_code == 200, done.text
    got = _accounts(admin_client)

    terms = _terms(admin_client, got["Sample Mortgage"])
    assert terms.status_code == 200, terms.text
    body = terms.json()
    assert (D(body["original_amount"]), body["started_on"], body["term_months"]) == (
        D(250000),
        "2020-03-01",
        360,
    )
    assert (D(body["annual_rate"]), D(body["required_payment"])) == (D("4.5"), D("1266.5"))
    assert (body["payment_frequency"], body["interest_method"]) == ("monthly", "daily_simple")
    assert [
        (r["effective_on"], D(r["annual_rate"]), r["payment"] and D(r["payment"]))
        for r in body["rates"][1:]
    ] == [("2023-03-01", D("6.25"), D(1310)), ("2024-03-01", D("5.1235"), None)]
    # No terms: the account is not a loan, there is no rate row, or Purser refused them.
    for name in ("Sample Plain Loan", "Sample Late Loan"):
        assert _terms(admin_client, got[name]).json() is None, name
    assert got["Sample Boat Loan"]["type"] == "checking"
    assert _terms(admin_client, got["Sample Boat Loan"]).status_code == 422
    # Refused terms warn, naming the account, and the import still lands.
    refused = [w for w in done.json()["warnings"] if w["code"] == "loan_terms_not_set"]
    assert len(refused) == 1
    assert "liabilities.sample_late_loan" in refused[0]["message"]


def test_a_mapped_loan_keeps_its_terms(admin_client: TestClient, tmp_path: Path) -> None:
    path = with_loans(build(tmp_path / "l.sqlite"))
    mine = admin_client.post(
        "/accounts", json={"name": "Mine", "type": "loan", "path": "liabilities.mine"}
    ).json()
    request = _loan_map(**{"Sample Mortgage": "liabilities.mine"})
    done = _upload(admin_client, "/import/quicken", path, request)
    assert done.status_code == 200, done.text
    assert _terms(admin_client, mine).json() is None


def _described(path: Path) -> Path:
    return _change(
        path,
        "ALTER TABLE categories ADD COLUMN description TEXT",
        "UPDATE categories SET description = ' Food and household ' WHERE name = 'Groceries'",
        # The category's own name, in another case: nothing to say.
        "UPDATE categories SET description = 'REPAIRS' WHERE name = 'Home:Repairs'",
        "UPDATE categories SET description = '  ' WHERE name = 'Salary'",
    )


def test_a_categorys_description_is_read(tmp_path: Path) -> None:
    source = quicken_mac.read(_described(build(tmp_path / "d.sqlite")))
    assert source.category_descriptions == {"Groceries": "Food and household"}
    # An older export has no such column: no descriptions, and the file reads.
    assert quicken_mac.read(build(tmp_path / "old.sqlite")).category_descriptions == {}


def test_an_import_describes_the_categories_it_creates(
    admin_client: TestClient, tmp_path: Path
) -> None:
    path = _change(
        _described(build(tmp_path / "d.sqlite")),
        "UPDATE categories SET description = 'Pay from the job' WHERE name = 'Salary'",
        f"UPDATE categories SET description = '{'x' * 600}' WHERE name = 'Home:Repairs'",
    )
    mine = admin_client.post(
        "/accounts",
        json={
            "name": "Pay",
            "type": "category_income",
            "path": "income.pay",
            "description": "Mine",
        },
    )
    assert mine.status_code == 201, mine.text
    request: dict[str, Any] = {
        "account_map": {
            "Everyday Checking": {"create": {}},
            "Pocket Savings": {"create": {}},
            "Sample Brokerage": None,
            "Old Card": None,
        },
        "category_map": {"Salary": "income.pay"},
    }
    done = _upload(admin_client, "/import/quicken", path, request)
    assert done.status_code == 200, done.text
    rows = admin_client.get("/categories").json()
    got = {r["path"]: r["description"] for r in rows}
    assert got["expenses.groceries"] == "Food and household"
    assert got["expenses.home.repairs"] == "x" * 500  # cut to what an account holds
    assert got["expenses.home"] is None  # a parent the file gives none
    assert got["income.pay"] == "Mine"  # a mapped category keeps its own


def _budgeted(path: Path) -> Path:
    """A budget and a schedule that name categories no transaction uses."""
    return _change(
        path,
        "ALTER TABLE categories ADD COLUMN description TEXT",
        "INSERT INTO categories (name, is_income) VALUES ('Pets:Vet', 0), ('Side Gig', 1),"
        " ('Gifts', 0), ('Hobbies', 0), ('Unbudgeted', 0)",
        "UPDATE categories SET description = 'Animal care' WHERE name = 'Pets:Vet'",
        "UPDATE categories SET description = 'Presents' WHERE name = 'Gifts'",
        "UPDATE categories SET description = 'Cuts' WHERE name = 'Hobbies'",
        "ALTER TABLE categories ADD COLUMN qdb_handle INTEGER",
        "UPDATE categories SET qdb_handle = 100 + rowid",
        "INSERT INTO categories (name, is_income, qdb_handle) VALUES ('_IntInc', 1, 90)",
        "CREATE TABLE budgets (id INTEGER PRIMARY KEY, target_qdb_handle INTEGER,"
        " target_kind INTEGER, is_group_row INTEGER, is_budgeted INTEGER)",
        # Pets:Vet budgeted; Unbudgeted not; Hobbies' handle as an account target
        # (kind 1) and as a group row; '_IntInc'; a handle no category has.
        "INSERT INTO budgets (target_qdb_handle, target_kind, is_group_row, is_budgeted)"
        " SELECT qdb_handle, 0, 0, 1 FROM categories"
        " WHERE name IN ('Pets:Vet', 'Groceries', '_IntInc')"
        " UNION ALL SELECT qdb_handle, 0, 0, 0 FROM categories WHERE name = 'Unbudgeted'"
        " UNION ALL SELECT qdb_handle, 1, 0, 1 FROM categories WHERE name = 'Hobbies'"
        " UNION ALL SELECT qdb_handle, 0, 1, 1 FROM categories WHERE name = 'Hobbies'"
        " UNION ALL SELECT 9999, 0, 0, 1",
        "CREATE TABLE scheduled_transactions (id INTEGER PRIMARY KEY, category TEXT)",
        "INSERT INTO scheduled_transactions (category) VALUES ('Side Gig'), ('--Split--'),"
        " ('_Other'), ('[Pocket Savings]')",
        "CREATE TABLE scheduled_transaction_splits (id INTEGER PRIMARY KEY, category TEXT)",
        "INSERT INTO scheduled_transaction_splits (category) VALUES ('Gifts'), ('Gifts')",
    )


def test_the_categories_budgets_and_schedules_name_are_read(tmp_path: Path) -> None:
    source = quicken_mac.read(_budgeted(build(tmp_path / "b.sqlite")))
    # Not the unbudgeted line, a transfer line, '_' and '[' names or the split mark.
    assert source.extra_categories == ["Gifts", "Groceries", "Pets:Vet", "Side Gig"]
    # Without the tables (an older export), or without a column, nothing is added.
    assert quicken_mac.read(build(tmp_path / "old.sqlite")).extra_categories == []
    cut = _change(
        build(tmp_path / "cut.sqlite"),
        "CREATE TABLE budgets (id INTEGER PRIMARY KEY, target_qdb_handle INTEGER)",
        "INSERT INTO budgets (target_qdb_handle) VALUES (1)",
    )
    assert quicken_mac.read(cut).extra_categories == []


def test_an_import_creates_the_categories_only_budgets_and_schedules_name(
    admin_client: TestClient, tmp_path: Path
) -> None:
    path = _budgeted(build(tmp_path / "b.sqlite"))
    request: dict[str, Any] = {
        "account_map": {
            "Everyday Checking": {"create": {}},
            "Pocket Savings": {"create": {}},
            "Sample Brokerage": None,
            "Old Card": None,
        }
    }
    preview = _upload(admin_client, "/import/quicken/preview", path, request)
    assert preview.status_code == 200, preview.text
    listed = {c["name"]: c for c in preview.json()["category_details"]}
    assert listed["Pets:Vet"]["entries"] == 0
    assert listed["Side Gig"]["resolves_to"][0]["path"] == "income.side_gig"
    assert listed["Gifts"]["resolves_to"][0]["path"] == "expenses.gifts"
    assert not {"Unbudgeted", "Hobbies", "_IntInc", "[Old Card]", "--Split--"} & listed.keys()
    assert "expenses.pets.vet" in preview.json()["categories_created"]
    done = _upload(admin_client, "/import/quicken", path, request)
    assert done.status_code == 200, done.text
    got = {r["path"]: r["description"] for r in admin_client.get("/categories").json()}
    assert got["expenses.pets.vet"] == "Animal care"
    assert got["expenses.gifts"] == "Presents"
    assert "income.side_gig" in got
    assert "expenses.unbudgeted" not in got
    assert "expenses.hobbies" not in got


def test_an_export_without_budgets_or_schedules_still_imports(
    admin_client: TestClient, tmp_path: Path
) -> None:
    path = build(tmp_path / "old.sqlite")
    request: dict[str, Any] = {
        "account_map": {
            "Everyday Checking": {"create": {}},
            "Pocket Savings": {"create": {}},
            "Sample Brokerage": None,
            "Old Card": None,
        }
    }
    done = _upload(admin_client, "/import/quicken", path, request)
    assert done.status_code == 200, done.text
