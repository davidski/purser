"""A card payment sized from what is owed so far, with no projection (issue #1675).

``schedules.payment_amount`` takes ``cycle_to_date`` and
``schedules.later_estimate`` takes ``none``. DESIGN.md section 6.7 says what
they pay. The downgrade turns them into the defaults, ``statement_balance``
and ``statement_average``.

Revision ID: 0152
Revises: 0151
Create Date: 2026-12-26

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0152"
down_revision: str | None = "0151"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PAYMENTS = ("statement_balance", "minimum_due", "fixed", "current_balance")
LATER = ("statement_average", "same_cycle_last_year", "fixed")


def _check(column: str, values: Sequence[str]) -> None:
    listed = ", ".join(f"'{value}'" for value in values)
    op.execute(f"ALTER TABLE schedules DROP CONSTRAINT schedules_{column}_check")
    op.execute(
        f"ALTER TABLE schedules ADD CONSTRAINT schedules_{column}_check"
        f" CHECK ({column} IN ({listed}))"
    )


def upgrade() -> None:
    _check("payment_amount", (*PAYMENTS, "cycle_to_date"))
    _check("later_estimate", (*LATER, "none"))


def downgrade() -> None:
    op.execute(
        "UPDATE schedules SET payment_amount = 'statement_balance'"
        " WHERE payment_amount = 'cycle_to_date'"
    )
    op.execute(
        "UPDATE schedules SET later_estimate = 'statement_average' WHERE later_estimate = 'none'"
    )
    _check("payment_amount", PAYMENTS)
    _check("later_estimate", LATER)
