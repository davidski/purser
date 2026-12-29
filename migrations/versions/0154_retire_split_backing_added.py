"""The retired event ``transaction.split_backing_added`` leaves stored
webhooks (issue #1597).

``merge.created`` says the same and is the only event of a match now, so the
older name left the registry. As 0102 and 0103 did for their retired events,
the name is removed from every subscription's ``event_types``: an OpenClaw
subscription is checked against the registry on every edit, so a stored name
the registry no longer has would refuse every edit of it (even turning it
off). A subscription that named only this event is left with none: it
receives nothing, as it would have, and an edit must name its events.

Data only, no schema change. The downgrade does not put the name back.

Revision ID: 0154
Revises: 0153
Create Date: 2026-12-26

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0154"
down_revision: str | None = "0153"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_SQL = """
UPDATE webhook_subscriptions
   SET event_types = array_remove(event_types, 'transaction.split_backing_added')
 WHERE 'transaction.split_backing_added' = ANY (event_types);
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    pass
