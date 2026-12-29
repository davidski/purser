"""Clearing marks on accounts without a bank feed (issue #1665, decision 461).

On a checking, savings, cash or credit-card account no bank feeds, a
transaction is not cleared until a person marks it. Three set-based steps:

- ``clearing_reopen`` keeps the sides on these accounts in ``clearing_open``
  too. Only its account test changes: migration 0149 says what the function
  and its triggers do.
- ``clearing_open`` gets the live sides on these accounts, less the rows a
  file posted, which are never listed. The first ``settle`` drops the rest of
  what is settled.
- ``cleared_marks`` gets what counted as cleared until now and would
  otherwise be listed: every counted side dated through the account's last
  standing reconcile (what decision 393 marked on an account with a feed);
  every one from before the starting balance or feed start of an account that
  has lost its feed; and the rows a file left uncleared that were posted
  since.

The marks stay on a downgrade: the older code does not read them on these
accounts.

DESIGN.md sections 3.7, 5.20 and 5.21 are updated in the same PR.

Revision ID: 0153
Revises: 0152
Create Date: 2026-12-25

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0153"
down_revision: str | None = "0152"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BY_HAND = (
    "(NOT a.is_virtual AND a.connection_id IS NULL"
    " AND a.type IN ('cash', 'checking', 'credit_card', 'savings'))"
)

# Migration 0149's, with the test of the account as a parameter.
REOPEN_DDL = """
CREATE OR REPLACE FUNCTION clearing_reopen(ids UUID[]) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  WITH RECURSIVE line(id) AS (
    SELECT DISTINCT i FROM unnest(ids) AS i
    UNION
    SELECT step.id FROM line CROSS JOIN LATERAL (
      SELECT t.superseded_by AS id FROM transactions t WHERE t.id = line.id
      UNION ALL
      SELECT r.id FROM transactions r WHERE r.reverses_id = line.id
    ) step
  )
  INSERT INTO clearing_open (transaction_id, account_id)
  SELECT DISTINCT line.id, leg.account_id
  FROM line
  CROSS JOIN LATERAL (
    SELECT FROM transactions t
    WHERE t.id = line.id AND t.status <> 'void'
      AND NOT EXISTS (SELECT 1 FROM transactions r WHERE r.reverses_id = line.id)
    OFFSET 0
  ) live
  CROSS JOIN LATERAL (
    SELECT p.account_id FROM postings p WHERE p.transaction_id = line.id OFFSET 0
  ) leg
  WHERE (SELECT NOT a.is_virtual AND {kept}
         FROM accounts a WHERE a.id = leg.account_id)
  ORDER BY 1, 2
  ON CONFLICT (transaction_id, account_id) DO UPDATE SET version = EXCLUDED.version;
END $$;
"""
KEPT = "(a.connection_id IS NOT NULL OR a.type IN ('cash', 'checking', 'credit_card', 'savings'))"

# A row its file left uncleared and that was posted in Purser later: posting
# writes the event after the row (``clearing.locally_posted_clause``).
POSTED_HERE = """
  EXISTS (SELECT 1 FROM events e
          WHERE e.entity_type = 'transaction' AND e.entity_id = t.id
            AND e.type = 'transaction.posted' AND e.at > t.created_at)
"""

OPEN_DDL = f"""
INSERT INTO clearing_open (transaction_id, account_id)
SELECT DISTINCT t.id, p.account_id
FROM accounts a
JOIN postings p ON p.account_id = a.id
JOIN transactions t ON t.id = p.transaction_id
WHERE {BY_HAND}
  AND t.status <> 'void'
  AND NOT EXISTS (SELECT 1 FROM transactions r WHERE r.reverses_id = t.id)
  AND NOT (t.origin = 'import' AND t.source_fetch_id IS NULL AND t.reverses_id IS NULL
           AND t.status = 'posted'
           AND NOT EXISTS (SELECT 1 FROM transactions c WHERE c.superseded_by = t.id)
           AND NOT {POSTED_HERE})
ON CONFLICT DO NOTHING;
"""

# ``reconciliation.last_reconciled`` in SQL: the newest date among the records
# that still stand. A later date wins over the start of a feed that is gone.
COVERED = f"""
WITH RECURSIVE chain AS (
  SELECT r.id AS rec, r.account_id, r.adjustment_tx_id AS tx
  FROM account_reconciliations r WHERE r.adjustment_tx_id IS NOT NULL
  UNION ALL
  SELECT c.rec, c.account_id, t.id FROM chain c JOIN transactions t ON t.reverses_id = c.tx
), net AS (
  SELECT c.rec, COALESCE(SUM(p.amount), 0) AS amount
  FROM chain c
  LEFT JOIN postings p ON p.transaction_id = c.tx AND p.account_id = c.account_id
  GROUP BY c.rec
), reconciled AS (
  SELECT r.account_id, MAX(r.as_of) AS through
  FROM account_reconciliations r LEFT JOIN net n ON n.rec = r.id
  WHERE r.adjustment_tx_id IS NULL OR n.amount <> 0
  GROUP BY r.account_id
), covered AS (
  SELECT a.id AS account_id,
         GREATEST(r.through, GREATEST(s.horizon, a.feed_start) - 1) AS through
  FROM accounts a
  LEFT JOIN reconciled r ON r.account_id = a.id
  LEFT JOIN account_starting_balances s ON s.account_id = a.id
  WHERE {BY_HAND}
)
"""

MARK_COVERED = f"""
{COVERED}
INSERT INTO cleared_marks (stable_id, account_id, marked_on)
SELECT DISTINCT t.stable_id, c.account_id, c.through
FROM covered c
JOIN postings p ON p.account_id = c.account_id
JOIN transactions t ON t.id = p.transaction_id AND t.date <= c.through
WHERE t.status IN ('pending', 'posted') AND t.superseded_by IS NULL
  AND NOT EXISTS (SELECT 1 FROM transactions r WHERE r.reverses_id = t.id)
  AND NOT (t.origin = 'import' AND t.source_fetch_id IS NULL AND t.reverses_id IS NULL)
  AND NOT EXISTS (
    SELECT 1 FROM postings o JOIN accounts e ON e.id = o.account_id
    WHERE o.transaction_id = t.id
      AND e.path IN ('equity.opening_balances', 'expenses.reconciliation_adjustments'))
ON CONFLICT DO NOTHING;
"""

# The current row of each such file row, through its corrections.
MARK_POSTED_SINCE = f"""
WITH RECURSIVE line AS (
  SELECT t.id, t.stable_id FROM transactions t
  WHERE t.origin = 'import' AND t.source_fetch_id IS NULL AND t.reverses_id IS NULL
    AND t.status = 'posted' AND {POSTED_HERE}
  UNION ALL
  SELECT r.id, r.stable_id FROM line JOIN transactions r ON r.reverses_id = line.id
)
INSERT INTO cleared_marks (stable_id, account_id, marked_on)
SELECT DISTINCT line.stable_id, a.id, CURRENT_DATE
FROM line
JOIN postings p ON p.transaction_id = line.id
JOIN accounts a ON a.id = p.account_id
WHERE {BY_HAND}
  AND NOT EXISTS (SELECT 1 FROM transactions r WHERE r.reverses_id = line.id)
ON CONFLICT DO NOTHING;
"""


def upgrade() -> None:
    op.execute(REOPEN_DDL.format(kept=KEPT))
    op.execute(OPEN_DDL)
    op.execute(MARK_COVERED)
    op.execute(MARK_POSTED_SINCE)


def downgrade() -> None:
    op.execute(REOPEN_DDL.format(kept="a.connection_id IS NOT NULL"))
    op.execute(
        "DELETE FROM clearing_open o USING accounts a"
        " WHERE a.id = o.account_id AND a.connection_id IS NULL"
    )
