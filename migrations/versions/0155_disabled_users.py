"""A person can be disabled (issue #1711, decision 465).

``users.disabled_at`` is when an administrator disabled the person; NULL
means enabled, which every existing account is. Who did it is in the audit
log.

The downgrade drops the column. Older code does not know that a disabled
person must stay out, but nothing of theirs works there either: disabling
ended their sign-ins, API tokens and password. An account linked to single
sign-on can sign in again after a downgrade.

DESIGN.md section 9.4 is updated in the same PR.

Revision ID: 0155
Revises: 0154
Create Date: 2026-12-27

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0155"
down_revision: str | None = "0154"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN disabled_at TIMESTAMPTZ")


def downgrade() -> None:
    op.execute("ALTER TABLE users DROP COLUMN disabled_at")
