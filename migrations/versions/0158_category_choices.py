"""The category a person or an agent chose for a transaction (issue #1611).

``category_choices`` holds one row per transaction, keyed by its public
identity (``stable_id``, shared by its revisions), with the category chosen
and when. A posted row is immutable, so confirming the category it already has
is recorded here and not by a correction; the choice outlives the audit rows,
which are pruned. It counts only while its category is the row's current one.
Deleting the category deletes its choices.

Choices made before this migration are not filled in: who made them is in the
encrypted audit payload, and a posted row a person changed is already theirs.

Revision ID: 0158
Revises: 0157
Create Date: 2026-12-28

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0158"
down_revision: str | None = "0157"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE TABLE category_choices (
    stable_id    uuid PRIMARY KEY,
    category_id  uuid NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    chosen_at    timestamptz NOT NULL DEFAULT now()
);
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute("DROP TABLE category_choices;")
