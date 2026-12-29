"""A match card of an entry no schedule made is keyed by the entry's public id
(issue #1638, decision 472).

The card's fingerprint is the memory of a rejected pair. It named the entry by
its row, and a released match or an unlinked transfer opens the entry again as
a new row, so the rejection was lost. It names ``transactions.stable_id`` now, which the new row
keeps: ``match:tx:<stable_id>:<bank row>``.

The copies of one entry can each have a card for the same bank row: Confirm,
Undo and "Not this one" leave an accepted card on the first copy and a
rejected one on the second. One of them takes the shared key, the one that
says what holds now:

1. an open card a person put back in review;
2. the person's latest decision, when it is a rejection;
3. an open card, then the accepted one, then a withdrawn one.

The others stay as history. The card that had the shared key takes the
winner's old one, which names a row nothing looks a card up by any more. When
a rejection wins, the matcher's own proposal of that very pair on a later copy
is closed with its card, with the audit rows the matcher writes: the person had
answered it already. One on a later version of the bank row is taken back by
the next matching pass, which follows the bank line (``_rejected_rows``).

The downgrade leaves the keys. The older code looks a rejection up by the row
the entry is now, so it still reads those of an entry that was never opened
again. It does not read one given after the entry was opened again, which it
did before this migration: under "when certain" the refused pair can then match
by itself. After a rollback, restore the backup from before the update, or set
matching to Recommend before the older version runs a pass.

Revision ID: 0157
Revises: 0155
Create Date: 2026-12-28

"""

from collections.abc import Sequence
from itertools import groupby
from typing import Any

import sqlalchemy as sa
from alembic import op

from purser import crypto

revision: str = "0157"
down_revision: str | None = "0155"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

REASON = "rejected_before"

# The cards of the entries that were opened again at least once, by a released
# match or an unlinked transfer (only the first leaves ``reopened_from_id``):
# for every other entry the row's id is the public id, and the key is right.
CARDS_SQL = """
SELECT s.id, s.fingerprint, s.status,
       'match:tx:' || entry.stable_id || ':' || split_part(s.fingerprint, ':', 4) AS key,
       EXISTS (SELECT 1 FROM matches m
                WHERE m.expected_id = entry.id
                  AND m.posted_id = split_part(s.fingerprint, ':', 4)::uuid
                  AND m.state = 'proposed' AND m.review_reason = 'returned') AS returned
  FROM suggestions s
  JOIN transactions entry ON entry.id = split_part(s.fingerprint, ':', 3)::uuid
 WHERE s.kind = 'match' AND s.fingerprint LIKE 'match:tx:%'
   AND EXISTS (SELECT 1 FROM transactions copy
                WHERE copy.stable_id = entry.stable_id AND copy.id <> copy.stable_id)
 ORDER BY key, s.decided_at DESC NULLS LAST, s.updated_at DESC, s.id
"""

CLOSE_PROPOSAL_SQL = """
UPDATE matches SET state = 'rejected', decided_at = now()
 WHERE state = 'proposed' AND review_reason IS DISTINCT FROM 'returned'
   AND posted_id = split_part(:key, ':', 4)::uuid
   AND expected_id IN (SELECT id FROM transactions
                        WHERE stable_id = split_part(:key, ':', 3)::uuid)
RETURNING id, expected_id, posted_id
"""

WITHDRAW_CARD_SQL = """
UPDATE suggestions SET status = 'withdrawn', decided_at = now(), decided_by = NULL,
       updated_at = now()
 WHERE id = :id
"""

# The columns audit.record writes for the system actor, as in 0109.
AUDIT_SQL = """
INSERT INTO audit_log (actor_token_id, action, entity_type, entity_id, before_after_enc,
                       kind, detail_enc, actor_kind, channel, outcome, account_ids, data_types)
VALUES (NULL, :action, :entity_type, :id, :before_after, 'change', :detail, 'system',
        'system', 'changed', ARRAY[]::uuid[], ARRAY[]::text[])
"""


def _holds_now(cards: list[Any]) -> Any:
    """The card of one entry and bank row that says what holds now. ``cards``
    come latest decision first."""
    returned = next((c for c in cards if c.status == "open" and c.returned), None)
    if returned is not None:
        return returned
    decided = next((c for c in cards if c.status in ("accepted", "rejected")), None)
    if decided is not None and decided.status == "rejected":
        return decided
    return next((c for c in cards if c.status == "open"), None) or decided or cards[0]


def _audit(
    bind: sa.Connection,
    action: str,
    entity_type: str,
    entity_id: Any,
    before: dict[str, Any] | None,
    after: dict[str, Any],
) -> None:
    bind.execute(
        sa.text(AUDIT_SQL),
        {
            "action": action,
            "entity_type": entity_type,
            "id": entity_id,
            "before_after": crypto.encrypt_json({"before": before, "after": after}),
            "detail": crypto.encrypt_json({"identity": {"kind": "system", "name": "System"}}),
        },
    )


def _close_answered(bind: sa.Connection, key: str, cards: list[Any]) -> None:
    """Close the matcher's open proposals of a pair the person had rejected,
    and their cards, as ``matching._rescind`` does."""
    for match in bind.execute(sa.text(CLOSE_PROPOSAL_SQL), {"key": key}).all():
        after = {
            "expected_id": str(match.expected_id),
            "posted_id": str(match.posted_id),
            "rescinded_match_ids": [str(match.id)],
            "reason": REASON,
        }
        _audit(bind, "match.rescind", "match", match.id, None, after)
    for card in cards:
        if card.status == "open":
            bind.execute(sa.text(WITHDRAW_CARD_SQL), {"id": card.id})
            after = {"fingerprint": card.fingerprint, "reason": REASON}
            _audit(bind, "suggestion.withdraw", "suggestion", card.id, {"status": "open"}, after)


def upgrade() -> None:
    crypto.ensure_key()  # fail before any write: the audit payload needs the key
    bind = op.get_bind()
    set_key = sa.text("UPDATE suggestions SET fingerprint = :key WHERE id = :id")
    rows = bind.execute(sa.text(CARDS_SQL)).all()
    for key, group in groupby(rows, key=lambda row: row.key):
        cards = list(group)
        winner = _holds_now(cards)
        if winner.fingerprint != key:
            holder = next((c for c in cards if c.fingerprint == key), None)
            if holder is not None:
                bind.execute(set_key, {"key": f"{key}:moving", "id": holder.id})
            bind.execute(set_key, {"key": key, "id": winner.id})
            if holder is not None:
                bind.execute(set_key, {"key": winner.fingerprint, "id": holder.id})
        if winner.status == "rejected":
            _close_answered(bind, key, cards)


def downgrade() -> None:
    pass
