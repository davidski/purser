"""Migration 0152 (#1675): the two new choices are stored, and the way down
turns them into the defaults."""

import uuid

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import IntegrityError

from tests.test_migration_transaction_voids import scratch_db  # noqa: F401 (fixture re-export)

ACCOUNT = sa.text(
    "INSERT INTO accounts (id, path, name, type, currency)"
    " VALUES (:id, CAST(:path AS ltree), 'Example', :type, 'USD')"
)
SCHEDULE = sa.text(
    "INSERT INTO schedules (id, name_enc, account_id, counterparty_account_id, rrule, dtstart,"
    " amount_type, estimate_basis, source, status, payment_amount, later_estimate)"
    " VALUES (gen_random_uuid(), 'x', :account, :card, 'FREQ=MONTHLY', '2026-10-01',"
    " 'estimated', 'last', 'manual', 'active', 'cycle_to_date', 'none')"
)


def test_the_new_choices_and_the_way_down(
    scratch_db: tuple[Config, sa.Engine],  # noqa: F811
) -> None:
    cfg, engine = scratch_db
    ids = {"account": uuid.uuid4(), "card": uuid.uuid4()}
    command.upgrade(cfg, "0151")
    with engine.begin() as conn:
        conn.execute(
            ACCOUNT,
            [
                {"id": ids["account"], "path": "assets.example", "type": "checking"},
                {"id": ids["card"], "path": "liabilities.example", "type": "credit_card"},
            ],
        )
    with (
        pytest.raises(IntegrityError, match=r"schedules_(payment_amount|later_estimate)_check"),
        engine.begin() as conn,
    ):
        conn.execute(SCHEDULE, ids)

    command.upgrade(cfg, "0152")
    with engine.begin() as conn:
        conn.execute(SCHEDULE, ids)

    command.downgrade(cfg, "0151")
    with engine.connect() as conn:
        row = conn.execute(sa.text("SELECT payment_amount, later_estimate FROM schedules")).one()
    assert tuple(row) == ("statement_balance", "statement_average")
    command.upgrade(cfg, "0152")
