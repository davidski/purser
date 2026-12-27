"""Reader for the SQLite database a Quicken exporter writes.

Some tools export a Quicken file to a SQLite database of decoded tables
(``accounts``, ``transactions``, ``transaction_splits``,
``investment_transactions``, ``security_prices``, ...), with a ``metadata``
table that carries ``schema_version``. This module reads such a database and
builds the very same results the Quicken for Mac reader does
(:class:`purser.core.quicken_mac.QuickenFile` and
:class:`purser.core.quicken_mac_investments.InvestmentFile`), so the import
service is shared unchanged: ``quicken_mac.read`` and
``quicken_mac_investments.read`` hand a file of this kind to :func:`read` and
:func:`read_investments`.

How the tables map:

* **Dates** are ``YYYY-MM-DD`` text; **money, shares and prices** are decimal
  text. Nothing is read as a float.
* **Register rows** are ``transactions``; a split row's lines are its
  ``transaction_splits``. Every line has a category path (``Parent:Child``) or
  is a transfer. A transfer is exact only when both rows name each other
  (``transfer_transaction_id`` both ways) in different accounts with opposite
  amounts; a transfer line then carries the other account and the date the
  other row has there. Any other transfer is a plain line without a category,
  as the Mac reader treats one whose other side does not match. A row from the
  payee ``Opening Balance`` with one line and no real transfer is an opening
  balance.
* **Investment accounts** (type ``Investing``) hold ``investment_transactions``.
  Shares: ``shares`` is the row's signed change; ``StkSplit`` carries the
  ratio (new shares per old share) in ``shares``. Within a day rows apply in
  ``register_key`` order. Cash: the row's three cash legs
  (``cash_basis_leg``, ``cash_remainder_leg``, ``cash_transfer_leg``) add up
  to its effect on the account's cash. A trade's legs are the securities line
  (basis plus gain), a reinvestment is income that bought shares, a transfer
  leg goes to the other account. The legs of shares added or removed in kind
  cancel and make no line. The account's other register rows (opening
  balances, rewards, fees) are cash lines too, so the per-day cash equals the
  export's own cash balance.
* **Lots**: ``security_open_lots`` gives each position's open shares, the
  check ``FilePosition.lots_agree`` makes against the share changes.
* **Closes**: ``security_prices``, plus, for a security it quotes too little,
  the price the export gives its position periods
  (``investment_position_balance_periods``), on each period's first day, so a
  holding is valued as the export values it.

Only the exporter's plain tables are read, never its views. The file is opened
through the Mac reader's hardened ``_open`` (read-only, nothing created beside
it, nothing the file carries is run, only the tables and columns in
``_READS`` readable, memory, values and time bounded). It reads
``metadata.schema_version`` first and refuses a version outside
:data:`SCHEMA_VERSIONS` with ``unsupported_schema``. mypy-strict
(``purser.core``).
"""

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date as date_type
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any

from purser.core import loans as core_loans
from purser.core import quicken_mac as mac
from purser.core import quicken_mac_investments as inv
from purser.core.quicken_mac import QuickenFileError

__all__ = ["SCHEMA_VERSIONS", "read", "read_investments"]

# The ``metadata.schema_version`` values this reader was written and tested
# against; another version is refused rather than guessed at.
SCHEMA_VERSIONS = range(96, 97)

_REQUIRED: dict[str, tuple[str, ...]] = {
    "metadata": ("key", "value"),
    "accounts": (
        "id",
        "name",
        "account_type",
        "account_subtype",
        "is_closed",
        "ira_type",
        "is_tax_deferred",
        "is_hidden",
    ),
    "categories": ("name", "is_income"),
    "transactions": (
        "id",
        "account_id",
        "transaction_date",
        "amount",
        "payee",
        "memo",
        "number",
        "category",
        "transfer_account_id",
        "transfer_transaction_id",
        "cleared",
    ),
    "transaction_splits": (
        "transaction_id",
        "line_number",
        "category",
        "transfer_account_id",
        "transfer_transaction_id",
        "memo",
        "amount",
    ),
    "securities": ("id", "name", "symbol", "security_type", "underlying_security_id"),
    "security_prices": ("security_id", "price_date", "price"),
    "investment_transactions": (
        "id",
        "account_id",
        "transaction_id",
        "register_key",
        "transaction_date",
        "transaction_type",
        "security_id",
        "shares",
        "cash_basis_leg",
        "cash_remainder_leg",
        "cash_transfer_leg",
    ),
    "security_open_lots": ("account_id", "security_id", "shares"),
    "investment_position_balance_periods": (
        "security_id",
        "balance_date",
        "shares",
        "price",
        "market_value",
    ),
}
# Tables an older export lacks (or has with fewer columns): without them the
# loan accounts are made without terms.
_OPTIONAL: dict[str, tuple[str, ...]] = {
    "loans": (
        "id",
        "account_id",
        "original_balance_cents",
        "original_length",
        "length_unit",
        "payments_per_year",
        "opening_date",
        "compounding_period",
    ),
    "loan_rate_changes": (
        "record_qid",
        "loan_id",
        "effective_date",
        "rate_percent",
        "payment_cents",
    ),
}
# Where a budget or a schedule names a category (read for the names only): an
# export lacking a table or its column adds none.
_USED: dict[str, tuple[str, ...]] = {
    # ``budget_lines`` is a view, which the reader never reads: its category
    # rows are a budget row's target found among the categories by handle.
    "budgets": ("target_qdb_handle", "target_kind", "is_group_row", "is_budgeted"),
    "scheduled_transactions": ("category",),
    "scheduled_transaction_splits": ("category",),
}
_USED_SQL = {
    "budgets": (
        'SELECT c."name" FROM "budgets" b JOIN "categories" c'
        ' ON c."qdb_handle" = b."target_qdb_handle"'
        ' WHERE b."target_kind" = 0 AND b."is_group_row" = 0 AND b."is_budgeted" = 1'
    ),
    "scheduled_transactions": 'SELECT "category" FROM "scheduled_transactions"',
    "scheduled_transaction_splits": 'SELECT "category" FROM "scheduled_transaction_splits"',
}
# A column an older export lacks: without it the categories carry no description.
_READS = {
    **_REQUIRED,
    **_OPTIONAL,
    **_USED,
    "categories": (*_REQUIRED["categories"], "description", "qdb_handle"),
}

_INVESTING = "Investing"
_OPENING_PAYEE = "Opening Balance"

# Investment ``transaction_type`` -> the action the share change is.
_ACTIONS: dict[str, str] = {
    "Bought": inv.BUY,
    "BoughtX": inv.BUY,
    "Sold": inv.SELL,
    "SoldX": inv.SELL,
    "ShtSell": inv.SELL,
    "ShtSellX": inv.SELL,
    "CvrShrt": inv.BUY,
    "CvrShrtX": inv.BUY,
    "Added": inv.ADD_SHARES,
    "Vest": inv.ADD_SHARES,
    "Grant": inv.ADD_SHARES,
    "Removed": inv.REMOVE_SHARES,
    "Exercise": inv.REMOVE_SHARES,
    "ExercisX": inv.REMOVE_SHARES,
    "Expire": inv.REMOVE_SHARES,
    "ReinvDiv": inv.REINVEST,
    "ReinvInt": inv.REINVEST,
    "ReinvLg": inv.REINVEST,
    "ReinvSh": inv.REINVEST,
    "ReinvMd": inv.REINVEST,
}
_SPLIT_TYPE = "StkSplit"
# Only an ESPP security's shares follow the splits of its underlying stock.
_ESPP = "ESPP"
# Cash-only rows that are income (the rest are other cash rows).
_INCOME_TYPES = frozenset(
    {
        "Div",
        "DivX",
        "IntInc",
        "IntIncX",
        "CGLong",
        "CGLongX",
        "CGShort",
        "CGShortX",
        "CGMid",
        "CGMidX",
        "RtrnCap",
        "RtrnCapX",
        "MiscInc",
        "MiscIncX",
    }
)

# Investment ``transaction_type`` -> the Quicken category it is income to.
# Quicken applies these from the action and stores none on the row; a row
# with a category of its own keeps it.
_ACTION_CATEGORIES: dict[str, str] = {
    **dict.fromkeys(("Div", "DivX", "ReinvDiv"), "_DivInc"),
    **dict.fromkeys(("IntInc", "IntIncX", "ReinvInt"), "_IntInc"),
    **dict.fromkeys(("CGLong", "CGLongX", "ReinvLg"), "_LT CapGnDst"),
    **dict.fromkeys(("CGShort", "CGShortX", "ReinvSh"), "_ST CapGnDst"),
    **dict.fromkeys(("CGMid", "CGMidX", "ReinvMd"), "_MT CapGnDst"),
}

_ZERO = Decimal(0)
# Below this many shares the export lists no open lot.
_DUST = Decimal("0.000001")
# The most the export's rounding of one open lot to six places moves it.
_LOT_ROUNDING = Decimal("0.0000005")
_CENT = Decimal("0.01")


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _day(value: Any) -> date_type | None:
    if not isinstance(value, str):
        return None
    try:
        day = date_type.fromisoformat(value)
    except ValueError:
        return None
    return day if mac.EARLIEST_DATE <= day <= mac.LATEST_DATE else None


def _cents(value: Any) -> Decimal | None:
    return mac.to_cents(value)


def _leg(value: Any) -> Decimal | None:
    """A cash leg, which is NULL when the register row was not extracted: that
    is no amount, not zero (``to_cents`` reads NULL as zero)."""
    return None if value is None else mac.to_cents(value)


def _unsupported(path: Path, what: str) -> QuickenFileError:
    return QuickenFileError(
        "unsupported_schema",
        f"{path} is a Quicken export database this version of Purser cannot read: {what}. "
        "Export it again with a matching exporter, or import the registers another way.",
    )


def _select(table: str, order: str = "") -> str:
    columns = ", ".join(f'"{c}"' for c in _REQUIRED.get(table) or _READS[table])
    return f'SELECT {columns} FROM "{table}"{order}'


# ---------------------------------------------------------------------------
# Opening
# ---------------------------------------------------------------------------


def _check_schema(path: Path, connection: mac.Connection) -> dict[str, set[str]]:
    columns = mac.table_columns(connection, _REQUIRED)
    if not {"key", "value"} <= columns.get("metadata", set()):
        raise _unsupported(path, "metadata.key or metadata.value is missing")
    missing = [
        f"{table}.{column}" if table in columns else table
        for table, needed in _REQUIRED.items()
        for column in needed
        if column not in columns.get(table, set())
    ]
    row = connection.execute("SELECT value FROM metadata WHERE key = ?", ("schema_version",))
    raw = row.fetchone()
    try:
        version = int(str(raw[0])) if raw is not None else None
    except ValueError:
        version = None
    if version is None or version not in SCHEMA_VERSIONS:
        want = f"{SCHEMA_VERSIONS.start}" + (
            f" to {SCHEMA_VERSIONS.stop - 1}" if len(SCHEMA_VERSIONS) > 1 else ""
        )
        raise _unsupported(path, f"its schema version is {version}, this reader handles {want}")
    if missing:
        names = list(dict.fromkeys(missing))
        raise _unsupported(path, f"{', '.join(names[:6])} is missing")
    return columns


# ---------------------------------------------------------------------------
# What both halves share
# ---------------------------------------------------------------------------


def _investment_kind(
    name: str, subtype: str | None, ira_type: str | None, tax_deferred: bool
) -> tuple[str, str | None]:
    """The Purser investment kind of an investment account, and a tax
    treatment when the kind's own is wrong for it. The export's ``ira_type``
    wins over a name that says otherwise; a name decides only where the
    export does not say."""
    label = name.casefold()
    roth = "roth" in label
    sub = (subtype or "").casefold()
    if sub == "401(k)":
        return ("roth_401k" if roth else "401k"), None
    if sub == "ira":
        ira = (ira_type or "").casefold()
        if ira == "roth" or (ira != "traditional" and roth):
            return "roth_ira", None
        return "traditional_ira", None
    if sub == "brokerage":
        if tax_deferred:
            return ("hsa", None) if "hsa" in label else ("other", "tax_deferred")
        if any(word in label for word in ("espp", "option", "rsu", "stock plan")):
            return "stock_plan", None
    return "brokerage", None


@dataclass
class _Account:
    pk: int
    name: str
    kind: str | None
    subtype: str | None
    closed: bool
    # Typed Investing, or holding investment rows (as the Mac reader reads it).
    investing: bool
    ira_type: str | None = None
    tax_deferred: bool = False
    hidden: bool = False

    @property
    def investment(self) -> tuple[str | None, str | None]:
        """The (kind, tax treatment override) of an investment account."""
        if not self.investing:
            return None, None
        return _investment_kind(self.name, self.subtype, self.ira_type, self.tax_deferred)

    @property
    def quicken_type(self) -> str:
        return f"{self.kind or ''}: {self.subtype}" if self.subtype else (self.kind or "")

    @property
    def suggested(self) -> str | None:
        kind = self.kind
        if self.investing:
            return "brokerage"
        if kind == "Banking":
            return "savings" if self.subtype == "Savings" else "checking"
        return {
            "Cash": "cash",
            "Credit Card": "credit_card",
            "Loan": "loan",
            "Asset": "property",
            "House": "property",
            "Vehicle": "property",
        }.get(kind or "")


@dataclass
class _Row:
    pk: int
    account: int
    day: date_type
    amount: Decimal
    payee: str | None
    memo: str | None
    number: str | None
    category: str | None
    transfer_account: int | None
    transfer_to: int | None
    cleared: str | None


@dataclass
class _Split:
    amount: Decimal
    category: str | None
    transfer_account: int | None
    transfer_to: int | None
    memo: str | None


@dataclass
class _Tables:
    accounts: dict[int, _Account]
    rows: dict[int, _Row]
    splits: dict[int, list[_Split]]
    category_kinds: dict[str, str]
    category_descriptions: dict[str, str]
    extra_categories: list[str]
    # (a, b): row a points at row b as the other side of a transfer.
    edges: set[tuple[int, int]]
    # Row -> its investment row's transfer leg: what it moves to or from the
    # other account, which is not always its register amount (an income row
    # that is paid out has the income as its amount).
    legs: dict[int, Decimal]
    # Row -> the lines it is read as: the one row on the other side of several
    # split lines to its account, whose amount is their sum (amount, memo).
    fan: dict[int, list[tuple[Decimal, str | None]]]
    stats: dict[str, int]
    # Investment ``transaction_type`` -> its category name, as ``category`` reads it.
    action_categories: dict[str, str | None]


def _descriptions(connection: mac.Connection, category: Any) -> dict[str, str]:
    """Each category's own description (category path -> text), where the
    export has the column. Quicken often repeats the category's name there, and
    that says nothing: it is left out, as is an empty one."""
    if "description" not in mac.table_columns(connection, ["categories"]).get("categories", ()):
        return {}
    sql = 'SELECT "name", "description" FROM "categories" ORDER BY "name"'
    out: dict[str, str] = {}
    for name, text in connection.execute(sql):
        shown, text = category(name) if isinstance(name, str) and name else None, _text(text)
        if shown is not None and text and text.casefold() != shown.split(":")[-1].casefold():
            out.setdefault(shown, text)
    return out


def _extra_categories(path: Path, connection: mac.Connection, category: Any) -> list[str]:
    """The categories a budget line or a scheduled transaction (or one of its
    splits) names, as ``category`` shows a transaction's: the import creates
    them although no transaction uses them. Quicken's own ``_`` names, the
    bracketed account names and the split placeholder are not categories."""
    have = mac.table_columns(connection, [*_USED, "categories"])
    found: set[str] = set()
    for table, columns in _USED.items():
        if not set(columns) <= have.get(table, set()):
            continue
        if table == "budgets" and "qdb_handle" not in have.get("categories", set()):
            continue
        for (value,) in connection.execute(_USED_SQL[table]):
            text = mac.shared_name(path, value)
            if text and text[0] not in "[_" and text != "--Split--":
                found.add(text)
                mac.too_many_categories(path, len(found))
    return sorted(n for n in map(category, found) if n is not None)


def _load(path: Path, connection: mac.Connection) -> _Tables:
    stats: dict[str, int] = defaultdict(int)
    accounts: dict[int, _Account] = {}
    holders = {
        r[0] for r in connection.execute('SELECT "account_id" FROM "investment_transactions"')
    }
    account_rows = list(connection.execute(_select("accounts", ' ORDER BY "id"')))
    labels = mac._unique_names([(r[0], mac.shared_name(path, r[1])) for r in account_rows])
    stats["duplicate_account_names"] = sum(
        1 for r in account_rows if _text(r[1]) is not None and labels[r[0]] != _text(r[1])
    )
    for pk, _name, kind, subtype, closed, ira_type, tax_deferred, hidden in account_rows:
        investing = _text(kind) == _INVESTING or pk in holders
        accounts[pk] = _Account(
            pk,
            str(labels[pk]),
            _text(kind),
            _text(subtype),
            bool(closed),
            investing,
            _text(ira_type),
            bool(tax_deferred),
            bool(hidden),
        )

    internal: dict[str, str | None] = {}  # Quicken's own ``_Name`` -> its category name
    kinds: dict[str, str] = {}
    table: list[tuple[str, Any]] = []
    for count, (name, is_income) in enumerate(connection.execute(_select("categories")), 1):
        mac.too_many_categories(path, count)
        table.append((mac.shared_name(path, name) or "", is_income))
    taken = {n for n, _ in table if n and n[0] != "_"}

    def category(value: Any) -> str | None:
        # Not a category: a split's placeholder, a transfer's bracketed account
        # name. Quicken's own ``_IntInc`` keeps its name without the
        # underscores (Purser's path label drops them anyway); a name that
        # then equals another category's gets " (internal)" so the two stay
        # apart.
        text = mac.shared_name(path, value)
        if text is None or text == "--Split--" or text[0] == "[":
            return None
        if text[0] != "_":
            return text
        if text not in internal:
            name: str | None = text.lstrip("_")
            while name and name in taken:
                name += " (internal)"
            if name:
                taken.add(name)
            internal[text] = name or None
        return internal[text]

    for name, is_income in sorted(table):  # sorted: the same names on every read
        shown = category(name) if name else None
        if shown is not None and is_income in (0, 1):
            kinds[shown] = "income" if is_income else "expense"
    descriptions = _descriptions(connection, category)
    extra = _extra_categories(path, connection, category)
    action_categories = {kind: category(name) for kind, name in _ACTION_CATEGORIES.items()}
    for shown in action_categories.values():
        if shown is not None:
            kinds.setdefault(shown, "income")

    rows: dict[int, _Row] = {}
    for record in connection.execute(_select("transactions", ' ORDER BY "transaction_date", "id"')):
        pk, account, when, amount, payee, memo, number, cat, xfer, xfer_to, cleared = record
        day, cents = _day(when), _cents(amount)
        if account not in accounts or day is None or cents is None:
            stats["unreadable_rows"] += 1
            continue
        rows[pk] = _Row(
            pk,
            account,
            day,
            cents,
            mac.shared_name(path, payee),
            _text(memo),
            _text(number),
            category(cat),
            xfer if xfer in accounts else None,
            xfer_to if isinstance(xfer_to, int) else None,
            _text(cleared),
        )

    splits: dict[int, list[_Split]] = defaultdict(list)
    for record in connection.execute(
        _select("transaction_splits", ' ORDER BY "transaction_id", "line_number"')
    ):
        parent, _line, cat, xfer, xfer_to, memo, amount = record
        cents = _cents(amount)
        if parent not in rows or cents is None:
            stats["unreadable_rows"] += 1
            continue
        splits[parent].append(
            _Split(
                cents,
                category(cat),
                xfer if xfer in accounts else None,
                xfer_to if isinstance(xfer_to, int) else None,
                _text(memo),
            )
        )

    transfer_legs: dict[int, Decimal] = {}
    for row_pk, leg_raw in connection.execute(
        'SELECT "transaction_id", "cash_transfer_leg" FROM "investment_transactions"'
    ):
        leg = _leg(leg_raw)
        if row_pk in rows and leg is not None:
            transfer_legs[row_pk] = leg

    # Transfer links. A row points at the other side; a split row's lines do.
    # Lines the export could not link (several lines to one account, one row
    # there) are linked here when exactly one row of that account points back
    # at the parent: with one such line, as it is; with several, when they add
    # up to that row's amount, which is then read as one line each (``fan``).
    # A zero line moves nothing and needs no link.
    edges: set[tuple[int, int]] = set()
    fan: dict[int, list[tuple[Decimal, str | None]]] = {}
    pointing: dict[tuple[int, int], list[int]] = defaultdict(list)  # (parent, account) -> rows
    for row in rows.values():
        if row.transfer_to is not None and row.transfer_to in rows:
            edges.add((row.pk, row.transfer_to))
            pointing[(row.transfer_to, row.account)].append(row.pk)
    for parent, lines in splits.items():
        for line in lines:
            if line.transfer_to is not None and line.transfer_to in rows:
                edges.add((parent, line.transfer_to))
        wanted: dict[int, list[_Split]] = defaultdict(list)
        for line in lines:
            if line.transfer_account is not None and line.transfer_to is None and line.amount != 0:
                wanted[line.transfer_account].append(line)
        for account, group in wanted.items():
            legs = pointing.get((parent, account), [])
            if len(legs) != 1:
                continue
            other = legs[0]
            if len(group) > 1 and (
                other in splits
                or sum((ln.amount for ln in group), _ZERO)
                + transfer_legs.get(other, rows[other].amount)
                != 0
            ):
                continue
            for line in group:
                line.transfer_to = other
            edges.add((parent, other))
            if len(group) > 1:
                fan[other] = [(-ln.amount, ln.memo) for ln in group]
    return _Tables(
        accounts,
        rows,
        dict(splits),
        kinds,
        descriptions,
        extra,
        edges,
        transfer_legs,
        fan,
        stats,
        action_categories,
    )


def _peer(tables: _Tables, row: _Row, other: int | None, amount: Decimal) -> _Row | None:
    """The row on the other side of an exact transfer: ``row`` and the peer
    name each other and sit in different accounts, and the peer carries the
    opposite amount, on its own or (a split row) on the line that transfers
    to ``row``'s account."""
    if other is None:
        return None
    peer = tables.rows.get(other)
    if (
        peer is None
        or peer.account == row.account
        or (row.pk, peer.pk) not in tables.edges
        or (peer.pk, row.pk) not in tables.edges
    ):
        return None
    lines = tables.splits.get(peer.pk)
    if lines is None:
        if peer.pk in tables.fan:
            return peer if any(part + amount == 0 for part, _ in tables.fan[peer.pk]) else None
        return peer if tables.legs.get(peer.pk, peer.amount) + amount == 0 else None
    return (
        peer
        if any(
            ln.transfer_account == row.account
            and ln.transfer_to in (None, row.pk)
            and ln.amount + amount == 0
            for ln in lines
        )
        else None
    )


# ---------------------------------------------------------------------------
# Loans
# ---------------------------------------------------------------------------

_PAYMENTS_A_YEAR: dict[int, core_loans.Frequency] = {
    12: "monthly",
    24: "semimonthly",
    26: "biweekly",
    52: "weekly",
}
_COMPOUNDING: dict[str, core_loans.Method] = {"daily": "daily_simple", "monthly": "monthly"}
_RATE_STEP = Decimal("0.0001")  # what a Purser rate keeps


def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _loans(connection: mac.Connection) -> dict[int, mac.QuickenLoan]:
    """Each loan account's terms (account id -> terms), from the export's
    ``loans`` and ``loan_rate_changes`` tables. An export without them, or a
    loan that cannot be read as terms (a unit, payment frequency or length
    Purser has none for, no amount or start, no rate), gives no entry: the
    account is then made without terms."""
    have = mac.table_columns(connection, _OPTIONAL)
    if any(not set(columns) <= have.get(table, set()) for table, columns in _OPTIONAL.items()):
        return {}
    rates: dict[int, dict[date_type, mac.QuickenLoanRate]] = defaultdict(dict)
    # Two rows for one date: the later record wins.
    # ponytail: ``record_qid`` orders as the export stores it (text sorts
    # "10" before "9"), numeric-aware ordering if an export ever needs it.
    for _qid, loan, on, percent, cents in connection.execute(
        _select("loan_rate_changes", ' ORDER BY "effective_date", "record_qid"')
    ):
        day, rate, payment = _day(on), _number(percent), _number(cents)
        if day is None or rate is None or not 0 <= rate < 1000:
            continue
        rates[loan][day] = mac.QuickenLoanRate(
            day,
            rate.quantize(_RATE_STEP),
            payment / 100 if payment is not None and payment > 0 else None,
        )
    out: dict[int, mac.QuickenLoan] = {}
    for pk, account, cents, length, unit, per_year, opened, compounding in connection.execute(
        _select("loans", ' ORDER BY "id"')
    ):
        amount, size, per = _number(cents), _number(length), _number(per_year)
        started = _day(opened)
        unit = (_text(unit) or "").lower()
        months = 0
        if size is not None:
            months = round(size * 12) if unit == "years" else round(size) if unit == "months" else 0
        frequency = _PAYMENTS_A_YEAR.get(int(per)) if per is not None and per == int(per) else None
        found = sorted(rates.get(pk, {}).values(), key=lambda r: r.effective_on)
        if (
            account in out
            or amount is None
            or amount <= 0
            or started is None
            or not 0 < months <= 2400
            or frequency is None
            or not found
        ):
            continue
        # The rate in force at the start is the loan's own, so a change dated
        # on or before the start folds into it.
        folded = [r for r in found if r.effective_on <= started]
        initial = folded[-1] if folded else found[0]
        out[account] = mac.QuickenLoan(
            original_amount=amount / 100,
            started_on=started,
            term_months=months,
            payment_frequency=frequency,
            interest_method=_COMPOUNDING.get((_text(compounding) or "").lower()),
            initial=initial,
            later=tuple(r for r in found if r.effective_on > max(started, initial.effective_on)),
        )
    return out


# ---------------------------------------------------------------------------
# The register
# ---------------------------------------------------------------------------


def read(path: Path, *, standalone: bool = False) -> mac.QuickenFile:
    """Read a Quicken exporter database as a register file. Raises
    :class:`QuickenFileError` (never a SQLite error) for one that cannot be
    used."""
    path = mac.resolve_path(path)
    with mac._open(path, standalone=standalone, reads=_READS, exporter=True) as (connection, notes):
        _check_schema(path, connection)
        try:
            result = _read(path, connection)
        except (ValueError, TypeError, ArithmeticError, LookupError) as exc:
            raise mac._wrong_kind(path) from exc
    result.notes = set(notes)
    return result


def _read(path: Path, connection: mac.Connection) -> mac.QuickenFile:
    tables = _load(path, connection)
    stats = {
        "accounts": len(tables.accounts),
        "transactions": 0,
        "reminders": 0,
        "investment_transactions": 0,
        "deleted_rows": 0,
        "deleted_lines": 0,
        "linked_transfers": 0,
        "unlinked_transfers": 0,
        "transfer_categories": 0,
        "amount_mismatches": 0,
        "unknown_account_types": 0,
        "duplicate_account_names": tables.stats["duplicate_account_names"],
        "off_noon_dates": 0,
        "unreadable_rows": tables.stats["unreadable_rows"],
    }

    def line(
        row: _Row,
        amount: Decimal,
        cat: str | None,
        xfer: int | None,
        to: int | None,
        memo: str | None,
    ) -> mac.QuickenLine:
        peer = _peer(tables, row, to, amount) if xfer is not None else None
        if peer is not None and peer.account == xfer:
            stats["linked_transfers"] += 1
            return mac.QuickenLine(amount, None, tables.accounts[peer.account].name, peer.day, memo)
        if xfer == row.account and to is None:
            # To the row's own account: the opening-balance convention.
            return mac.QuickenLine(amount, None, tables.accounts[xfer].name, None, memo)
        if xfer is not None and amount != 0:
            stats["unlinked_transfers"] += 1
        return mac.QuickenLine(amount, cat, None, None, memo)

    loans = _loans(connection)
    accounts = [
        mac.QuickenAccount(
            name=a.name,
            quicken_type=a.quicken_type,
            suggested_type=a.suggested,
            investment=a.investing,
            closed=a.closed,
            closed_on=None,
            currency="USD",
            investment_kind=a.investment[0],
            tax_treatment=a.investment[1],
            hidden=a.hidden,
            loan=loans.get(a.pk),
        )
        for a in tables.accounts.values()
    ]
    stats["unknown_account_types"] = sum(1 for a in accounts if a.suggested_type is None)

    transactions: dict[str, list[mac.QuickenTransaction]] = {}
    last_day: dict[int, date_type] = {}
    for row in tables.rows.values():
        account = tables.accounts[row.account]
        last_day[row.account] = max(last_day.get(row.account, row.day), row.day)
        lines: tuple[mac.QuickenLine, ...] = ()
        kind = "cash"
        if account.investing:
            kind = "investment"
            stats["investment_transactions"] += 1
        else:
            stats["transactions"] += 1
            parts = tables.splits.get(row.pk)
            if parts:
                lines = tuple(
                    line(row, s.amount, s.category, s.transfer_account, s.transfer_to, s.memo)
                    for s in parts
                )
            else:
                # The one row on the other side of several split lines is read
                # as one line each, so every transfer has its own other side.
                lines = tuple(
                    line(row, amount, row.category, row.transfer_account, row.transfer_to, memo)
                    for amount, memo in tables.fan.get(row.pk, [(row.amount, None)])
                )
            if sum((ln.amount for ln in lines), _ZERO) != row.amount:
                stats["amount_mismatches"] += 1
            if (
                row.payee == _OPENING_PAYEE
                and len(lines) == 1
                and (lines[0].transfer_account in (None, account.name))
            ):
                kind = "opening"
        transactions.setdefault(account.name, []).append(
            mac.QuickenTransaction(
                date=row.day,
                amount=row.amount,
                payee=row.payee,
                memo=row.memo,
                check_number=row.number,
                cleared=row.cleared in ("c", "R"),
                reconciled=row.cleared == "R",
                kind=kind,
                lines=lines,
            )
        )
    # The export keeps no closing date: a closed account closes on its last row.
    for pk, account in tables.accounts.items():
        if account.closed and pk in last_day:
            index = next(i for i, a in enumerate(accounts) if a.name == account.name)
            accounts[index] = replace(accounts[index], closed_on=last_day[pk])
    return mac.QuickenFile(
        accounts=accounts,
        transactions=transactions,
        category_kinds=tables.category_kinds,
        category_descriptions=tables.category_descriptions,
        extra_categories=tables.extra_categories,
        model_version=None,
        stats=stats,
    )


# ---------------------------------------------------------------------------
# The investment side
# ---------------------------------------------------------------------------


def read_investments(path: Path, *, standalone: bool = False) -> inv.InvestmentFile:
    """Read the investment side of a Quicken exporter database. Raises
    :class:`QuickenFileError` (never a SQLite error) for one that cannot be
    used."""
    path = mac.resolve_path(path)
    with mac._open(path, standalone=standalone, reads=_READS, exporter=True) as (connection, notes):
        _check_schema(path, connection)
        try:
            result = _read_investments(path, connection)
        except (ValueError, TypeError, ArithmeticError, LookupError) as exc:
            raise mac._wrong_kind(path) from exc
    result.notes = set(notes)
    return result


def _unique(names: Sequence[tuple[int, str | None]], fallback: str) -> dict[int, str]:
    out: dict[int, str] = {}
    taken: set[str] = set()
    for pk, name in names:
        label = name or f"{fallback} {pk}"
        if label in taken:
            label = f"{label} ({pk})"
        taken.add(label)
        out[pk] = label
    return out


def _read_investments(path: Path, connection: mac.Connection) -> inv.InvestmentFile:
    tables = _load(path, connection)
    stats = {
        "investment_rows": 0,
        "share_rows": 0,
        "split_rows": 0,
        "income_rows": 0,
        "unknown_action_rows": 0,
        "deleted_rows": 0,
        "unreadable_rows": tables.stats["unreadable_rows"],
        "quotes": 0,
        "quotes_skipped": 0,
        "off_noon_dates": 0,
        "dust_positions": 0,
        "lot_rounding_positions": 0,
    }
    result = inv.InvestmentFile(stats=stats, category_kinds=dict(tables.category_kinds))

    investing = {pk for pk, a in tables.accounts.items() if a.investing}
    for pk, a in tables.accounts.items():
        if pk in investing:
            result.accounts.append(
                inv.InvestmentAccount(
                    name=a.name,
                    quicken_type=a.quicken_type,
                    closed=a.closed,
                    closed_on=None,
                    currency="USD",
                    investment_kind=a.investment[0],
                    tax_treatment=a.investment[1],
                    hidden=a.hidden,
                )
            )
            result.cash_lines[a.name] = []

    security_rows = list(connection.execute(_select("securities", ' ORDER BY "id"')))
    names = _unique([(r[0], mac.shared_name(path, r[1])) for r in security_rows], "Security")
    underlying: dict[int, int] = {}
    for pk, _name, symbol, kind, base in security_rows:
        result.securities[names[pk]] = inv.Security(names[pk], mac.shared_name(path, symbol))
        if isinstance(base, int) and _text(kind) == _ESPP:
            underlying[pk] = base
    # Per position, the day and register key of every change, to replay an
    # ESPP's changes with its underlying's splits in the source's order.
    splits: dict[tuple[int, int], list[tuple[date_type, int, Fraction]]] = defaultdict(list)
    stamped: dict[tuple[int, int], list[tuple[date_type, int, inv.ShareChange]]] = defaultdict(list)

    def quote_label(pk: Any) -> str | None:
        return names.get(pk)

    # The investment rows, in the account's register order within a day.
    by_row: dict[int, tuple[Any, ...]] = {}
    ordered = list(
        connection.execute(
            _select("investment_transactions", ' ORDER BY "transaction_date", "register_key", "id"')
        )
    )
    for record in ordered:
        if record[2] is not None:
            by_row[record[2]] = record

    def peer_kind(peer: _Row) -> str:
        if peer.account in investing:
            return inv.INVESTMENT_TRANSFER
        return inv.REGISTER_TRANSFER

    cash: dict[int, dict[date_type, Decimal]] = defaultdict(lambda: defaultdict(lambda: _ZERO))

    def add_line(account: _Account, item: inv.CashLine) -> None:
        result.cash_lines[account.name].append(item)
        cash[account.pk][item.on] += item.amount

    def transfer(
        account: _Account,
        row: _Row | None,
        day: date_type,
        amount: Decimal,
        legs: list[inv.CashLine],
        payee: str | None,
    ) -> bool:
        """Emit a transfer line when ``row`` has an exact peer."""
        if row is None:
            return False
        parts = [part for part, _ in tables.fan.get(row.pk, [])]
        if sum(parts, _ZERO) != amount:
            parts = [amount]
        found = [_peer(tables, row, row.transfer_to, part) for part in parts]
        if any(peer is None for peer in found):
            return False
        for part, peer in zip(parts, found, strict=True):
            assert peer is not None
            legs.append(
                inv.CashLine(
                    day,
                    part,
                    peer_kind(peer),
                    payee=payee,
                    peer=tables.accounts[peer.account].name,
                    peer_on=peer.day,
                )
            )
        return True

    for record in ordered:
        pk, account_pk, row_pk, key, when, kind, sec_pk, shares_raw, b_raw, m_raw, t_raw = record
        account = tables.accounts.get(account_pk)
        day = _day(when)
        legs = [_leg(b_raw), _leg(m_raw), _leg(t_raw)]
        if account is None or day is None:
            stats["unreadable_rows"] += 1
            continue
        basis, remainder, moved = (leg or _ZERO for leg in legs)
        stats["investment_rows"] += 1
        row = tables.rows.get(row_pk) if isinstance(row_pk, int) else None
        security = names.get(sec_pk)
        shares = inv.to_shares(shares_raw) if shares_raw is not None else None
        if shares_raw is not None and shares is None:
            stats["unreadable_rows"] += 1
            continue
        shares = shares or _ZERO
        position = None
        if security is not None:
            position = result.positions.setdefault(
                (account.name, security), inv.FilePosition(account.name, security)
            )
        action = _ACTIONS.get(kind)
        order = key if isinstance(key, int) else 0
        # Shares.
        if position is not None:
            if kind == _SPLIT_TYPE:
                # The ratio is written at full precision: not rounded to shares.
                ratio = inv.split_ratio(shares_raw, "1")
                if ratio is not None:
                    stats["split_rows"] += 1
                    change = inv.ShareChange(day, inv.SPLIT, _ZERO, ratio)
                    position.changes.append(change)
                    splits[(account.pk, sec_pk)].append((day, order, ratio))
                    stamped[(account.pk, sec_pk)].append((day, order, change))
            elif shares != 0:
                if action is None:
                    stats["unknown_action_rows"] += 1
                stats["share_rows"] += 1
                change = inv.ShareChange(day, action or inv.OTHER, shares)
                position.changes.append(change)
                stamped[(account.pk, sec_pk)].append((day, order, change))
        # Cash. A NULL leg is no amount: the share change above stands, the
        # row's cash is what cannot be read.
        if any(leg is None for leg in legs):
            stats["unreadable_rows"] += 1
            continue
        payee = row.payee if row is not None else None
        cat = row.category if row is not None else None
        if cat is None:
            cat = tables.action_categories.get(kind)
        emitted: list[inv.CashLine] = []
        moves_shares = position is not None and (kind == _SPLIT_TYPE or shares != 0)
        if action == inv.REINVEST and moves_shares:
            if remainder > 0:
                emitted.append(
                    inv.CashLine(
                        day,
                        remainder,
                        inv.CASH_INCOME,
                        category=cat,
                        security=security,
                        reinvested=True,
                    )
                )
            if basis != 0:
                emitted.append(inv.CashLine(day, basis, inv.SECURITIES, security=security))
            rest = remainder if remainder <= 0 else _ZERO
            if rest != 0:
                emitted.append(
                    inv.CashLine(day, rest, inv.CASH_ROW, category=cat, security=security)
                )
        elif moves_shares:
            trade = basis + remainder
            in_kind = action in (inv.ADD_SHARES, inv.REMOVE_SHARES) or action is None
            if in_kind and trade + moved == 0 and (row is None or row.transfer_to is None):
                trade = moved = _ZERO  # shares in or out, no cash: the legs cancel
            if trade != 0:
                emitted.append(inv.CashLine(day, trade, inv.SECURITIES, security=security))
        else:
            amount = basis + remainder
            if amount != 0:
                if kind in _INCOME_TYPES:
                    stats["income_rows"] += 1
                    emitted.append(
                        inv.CashLine(day, amount, inv.CASH_INCOME, category=cat, security=security)
                    )
                else:
                    emitted.append(
                        inv.CashLine(
                            day, amount, inv.CASH_ROW, category=cat, security=security, payee=payee
                        )
                    )
        if moved != 0 and not transfer(account, row, day, moved, emitted, payee):
            emitted.append(inv.CashLine(day, moved, inv.CASH_ROW, category=cat, payee=payee))
        for item in emitted:
            add_line(account, item)

    # The account's other register rows: opening balances, rewards, fees.
    for row in tables.rows.values():
        account = tables.accounts[row.account]
        if row.pk in by_row or account.pk not in investing:
            continue
        if row.amount == 0:
            continue
        emitted = []
        if transfer(account, row, row.day, row.amount, emitted, row.payee):
            pass
        elif row.payee == _OPENING_PAYEE:
            emitted.append(inv.CashLine(row.day, row.amount, inv.OPENING))
        else:
            emitted.append(
                inv.CashLine(
                    row.day, row.amount, inv.CASH_ROW, category=row.category, payee=row.payee
                )
            )
        for item in emitted:
            add_line(account, item)

    # Cash of every account: the investment ones from their lines, the rest
    # from their register rows.
    for row in tables.rows.values():
        if row.account not in investing:
            cash[row.account][row.day] += row.amount
    for pk, by_day in cash.items():
        result.cash[tables.accounts[pk].name] = sorted(
            (day, amount) for day, amount in by_day.items() if amount != 0
        )

    # An ESPP security's shares follow the splits of the stock it is based on
    # in the same account (an option's do not).
    for (account_pk, base), found in splits.items():
        for sec_pk, parent in underlying.items():
            key = (tables.accounts[account_pk].name, names[sec_pk])
            if parent == base and key in result.positions:
                merged = stamped[(account_pk, sec_pk)] + [
                    (d, k, inv.ShareChange(d, inv.SPLIT, _ZERO, r)) for d, k, r in found
                ]
                merged.sort(key=lambda item: item[:2])  # a day keeps the register's order
                result.positions[key].changes[:] = [change for _d, _k, change in merged]

    # The file's own share accounting: the open lots, per position.
    lots: dict[tuple[str, str], Decimal] = defaultdict(lambda: _ZERO)
    lot_rows: dict[tuple[str, str], int] = defaultdict(int)
    for account_pk, sec_pk, shares_raw in connection.execute(_select("security_open_lots")):
        open_shares = inv.to_shares(shares_raw)
        if account_pk in tables.accounts and sec_pk in names and open_shares is not None:
            lots[(tables.accounts[account_pk].name, names[sec_pk])] += open_shares
            lot_rows[(tables.accounts[account_pk].name, names[sec_pk])] += 1
    for key, position in result.positions.items():
        listed = key in lots
        position.lot_units = lots[key].quantize(inv.SHARES)
        held = position.holdings()
        derived = held[-1].quantity if held else _ZERO
        # The export rounds each lot to six places: counts that differ by no
        # more than that rounding agree.
        if (
            listed
            and position.lot_units != derived
            and abs(derived - position.lot_units) <= _LOT_ROUNDING * lot_rows[key]
        ):
            position.lot_units = derived
            stats["lot_rounding_positions"] += 1
        # It lists no lot for a holding under a millionth of a share (rounding
        # dust): that is no disagreement with the count.
        if not listed and held and abs(derived) < _DUST:
            position.lot_units = derived
            stats["dust_positions"] += derived != 0

    # Closes: one per security and day, above zero.
    quotes: dict[str, dict[date_type, Decimal]] = defaultdict(dict)
    for sec_pk, quoted, price in connection.execute(
        _select("security_prices", ' ORDER BY "security_id", "price_date"')
    ):
        label = quote_label(sec_pk)
        when = _day(quoted)
        close = inv.to_price(price)
        if label is None or when is None or close is None or close <= 0:
            stats["quotes_skipped"] += 1
            continue
        quotes[label][when] = close
        stats["quotes"] += 1
    # A security the file quotes too little (a plan's fixed-income fund, an
    # option) has no close for the days its positions are priced. The export
    # prices every position period itself: where that price is not the close
    # in effect (none, or another), it is the close for the period's first day.
    # Two accounts holding one security on one day can carry prices a rounding
    # apart (the price is the position's value over its shares), so the larger
    # position's price is used: it is the more exact.
    priced: dict[tuple[str, date_type], tuple[Decimal, Decimal]] = {}
    for sec_pk, begun, shares_raw, price, value in connection.execute(
        _select("investment_position_balance_periods", ' WHERE "price" IS NOT NULL')
    ):
        label = quote_label(sec_pk)
        when = _day(begun)
        close = inv.to_price(price)
        held_shares = inv.to_shares(shares_raw)
        worth = _cents(value)
        if (
            label is None
            or when is None
            or close is None
            or close <= 0
            or not held_shares
            or worth is None
        ):
            continue
        if (label, when) not in priced or abs(worth) > priced[(label, when)][0]:
            priced[(label, when)] = (abs(worth), close)
    quoted = {label: sorted(by_date.items()) for label, by_date in quotes.items()}
    latest: dict[str, tuple[date_type, Decimal]] = {}  # the newest close taken from a position
    for (label, when), (_worth, close) in sorted(priced.items(), key=lambda item: item[0][::-1]):
        series = quoted.get(label, [])
        at = bisect_right(series, when, key=lambda point: point[0])
        in_effect = series[at - 1] if at else None
        if label in latest and (in_effect is None or latest[label][0] > in_effect[0]):
            in_effect = latest[label]
        if in_effect is None or (in_effect[1] != close and in_effect[0] != when):
            quotes[label][when] = close
            latest[label] = (when, close)
            stats["quotes"] += 1
    for label, by_date in quotes.items():
        result.quotes[label] = sorted(by_date.items())
    return result
