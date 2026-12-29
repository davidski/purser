"""Migration 0155 (#1711): everyone who exists is enabled, and the way down."""

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from tests.test_migration_transaction_voids import scratch_db  # noqa: F401 (fixture re-export)


def test_everyone_starts_enabled_and_the_way_down(
    scratch_db: tuple[Config, sa.Engine],  # noqa: F811
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0154")
    with engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO users (email) VALUES ('person@example.com')"))

    command.upgrade(cfg, "0155")
    with engine.begin() as conn:
        assert conn.execute(sa.text("SELECT disabled_at FROM users")).scalar_one() is None
        conn.execute(sa.text("UPDATE users SET disabled_at = now()"))

    command.downgrade(cfg, "0154")
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT email FROM users")).scalar_one() == "person@example.com"
        assert "disabled_at" not in {c["name"] for c in sa.inspect(conn).get_columns("users")}
    command.upgrade(cfg, "0155")
