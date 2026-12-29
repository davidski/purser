"""A category a person confirms is theirs, on one row or on many (#1611).

Naming the category a row already has records it as the person's choice and
leaves the ledger row as it is. No rule applied to history, match, automatic
link or "split like last time" card may take it away, whatever is undone,
corrected or pruned since. ``category_choices`` holds it; it counts only while
its category is the row's.

Synthetic data only; dates come from the pinned clock (#533).
"""

import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from purser import categorize, hand_entries, ledger, transfers
from purser.models import AuditLog, CategoryChoice, Event, Match, Transaction
from tests.conftest import today
from tests.test_category_source_after_edit import (
    SOURCES,
    _edit,
    _filed,
    _live,
    _ok,
    _other_side,
    _prune_audit_log,
    _undo,
)
from tests.test_hand_entry_settlement import (
    CHECKING,
    DINING,
    SAVINGS,
    UNCATEGORIZED,
    UTILITIES,
    _agent_headers,
    _entry,
    _feed,
    _register,
    _session,
    seeded,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("seeded")


def _apply_rule(client: TestClient, category: str) -> dict[str, Any]:
    """A new rule that files every such bank row under ``category``, applied
    to past transactions, posted ones included."""
    ids = {c["path"]: c["id"] for c in _ok(client.get("/categories"))}
    body = {
        "type": "categorize",
        "match_field": "description",
        "match_mode": "contains",
        "match_text": "SYNTHETIC FEED ROW",
        "category_id": ids[category],
        "activate": True,
    }
    rule = _ok(client.post("/rules", json=body))["id"]
    apply = {"dry_run": False, "posted": "correct"}
    return dict(_ok(client.post(f"/rules/{rule}/apply-history", json=apply)))


def _category(client: TestClient, row: str) -> str:
    return str(_ok(client.get(f"/transactions/{row}"))["category_path"])


def _categorize(client: TestClient, rows: list[str], category: str) -> dict[str, Any]:
    body = {"transaction_ids": rows, "category": category}
    return dict(_ok(client.post("/transactions/categorize", json=body)))


class TestConfirmingSeveralRows:
    def test_a_later_rule_leaves_them(self, client: TestClient) -> None:
        rows = [_feed(amount="-42.00"), _feed(amount="-43.00")]
        assert _apply_rule(client, UTILITIES)["posted"] == 2

        out = _categorize(client, rows, UTILITIES)
        assert out["counts"] == {"changed": 0, "unchanged": 2, "refused": 0}

        applied = _apply_rule(client, DINING)
        assert [_category(client, row) for row in rows] == [UTILITIES, UTILITIES]
        assert applied["skipped_user_categorized"] == 2

    @SOURCES
    @pytest.mark.parametrize("status", ["posted", "pending"])
    def test_whoever_filed_them(self, client: TestClient, source: str, status: str) -> None:
        rows = [_filed(source, status=status, amount=a) for a in ("-42.00", "-43.00")]
        _categorize(client, rows, UTILITIES)
        _apply_rule(client, DINING)
        assert [_category(client, row) for row in rows] == [UTILITIES, UTILITIES]

    def test_the_ledger_is_left_as_it_is(self, client: TestClient) -> None:
        rows = [_filed("rule", amount=a) for a in ("-42.00", "-43.00")]
        before = [_live(row) for row in rows], _posted_events(), _register(client)[0]["balance"]
        _categorize(client, rows, UTILITIES)
        after = [_live(row) for row in rows], _posted_events(), _register(client)[0]["balance"]
        assert after == before

    def test_confirming_again_writes_nothing(self, client: TestClient) -> None:
        rows = [_filed("rule", amount=a) for a in ("-42.00", "-43.00")]
        _categorize(client, rows, UTILITIES)
        written = _written()
        _categorize(client, rows, UTILITIES)
        assert _written() == written

    def test_retrying_a_change_writes_nothing(self, client: TestClient) -> None:
        rows = [_filed("rule"), _filed("rule", status="pending", amount="-43.00")]
        assert _categorize(client, rows, DINING)["counts"]["changed"] == 2
        written = _written()
        assert _categorize(client, rows, DINING)["counts"]["unchanged"] == 2
        assert _written() == written

    def test_a_dry_run_writes_nothing(self, client: TestClient) -> None:
        row, written = _filed("rule"), _written()
        body = {"transaction_ids": [row], "category": UTILITIES, "dry_run": True}
        out = _ok(client.post("/transactions/categorize", json=body))
        assert (out["counts"]["unchanged"], _written()) == (1, written)

    def test_uncategorized_is_not_a_choice(self, client: TestClient) -> None:
        row, written = _feed(), _written()
        assert _categorize(client, [row], UNCATEGORIZED)["counts"]["unchanged"] == 1
        assert _written() == written

    def test_an_agents_batch_counts_too(self, client: TestClient) -> None:
        row = _filed("rule")
        _ok(
            client.post(
                "/transactions/categorize",
                json={"transaction_ids": [row], "category": UTILITIES},
                headers=_agent_headers(client),
            )
        )
        _apply_rule(client, DINING)
        assert _category(client, row) == UTILITIES


def _posted_events() -> int:
    with _session() as session:
        return session.scalars(
            select(func.count()).select_from(Event).where(Event.type == "transaction.posted")
        ).one()


def _written() -> tuple[int, int, Any]:
    """What a confirmation could write: change records, revisions, choices."""
    with _session() as session:
        return (
            session.scalars(
                select(func.count()).select_from(AuditLog).where(AuditLog.kind == "change")
            ).one(),
            session.scalars(select(func.count()).select_from(Transaction)).one(),
            session.scalars(select(func.max(CategoryChoice.chosen_at))).one(),
        )


def _patch(client: TestClient, row: str, category: str = UTILITIES) -> dict[str, Any]:
    return dict(_ok(client.patch(f"/transactions/{row}", json={"category": category})))


def _batch(client: TestClient, row: str) -> dict[str, Any]:
    return _categorize(client, [row], UTILITIES)


#: The two ways to confirm: one row (PATCH) and several (the batch route).
CONFIRMED = pytest.mark.parametrize("confirm", [_patch, _batch], ids=["one row", "several rows"])
STATUSES = pytest.mark.parametrize("status", ["posted", "pending"])


class TestConfirmingOneRow:
    """The same as in a batch: recorded, and the row stays where it was."""

    @STATUSES
    def test_the_row_is_not_rewritten(self, client: TestClient, status: str) -> None:
        rows = [_filed("rule", status=status, amount=a) for a in ("-42.00", "-43.00", "-44.00")]
        first = rows[0]
        order = [r["id"] for r in _register(client, CHECKING)]
        revision, events = _live(first), _posted_events()

        assert _patch(client, first)["id"] == first
        assert _live(first) == revision
        assert [r["id"] for r in _register(client, CHECKING)] == order
        assert _posted_events() == events

    def test_with_another_field_it_is_corrected(self, client: TestClient) -> None:
        row = _filed("rule")
        revision = _live(row)
        body = {"category": UTILITIES, "payee": "City Power"}
        _ok(client.patch(f"/transactions/{row}", json=body))
        assert _live(row) != revision
        _apply_rule(client, DINING)
        assert _category(client, row) == UTILITIES

    def test_a_matched_row_keeps_its_match(self, client: TestClient) -> None:
        row, entry = _feed(), _entry(client)
        match = _ok(client.post("/matching/match", json={"expected_id": entry, "posted_id": row}))
        revision = _live(row)
        _patch(client, row)
        assert _live(row) == revision
        with _session() as session:
            assert session.get_one(Match, uuid.UUID(match["id"])).state == "confirmed"

    def test_on_a_closed_account(self, client: TestClient) -> None:
        """One row is recorded there, as a correction of it is allowed; a
        batch refuses it."""
        row = _filed("rule")
        _patch(client, _feed(amount="42.00"))  # closing needs a zero balance
        account = next(a for a in _ok(client.get("/accounts")) if a["path"] == CHECKING)
        _ok(client.post(f"/accounts/{account['id']}/close", json={}))
        revision = _live(row)
        assert _categorize(client, [row], UTILITIES)["counts"]["refused"] == 1
        _patch(client, row)
        assert _live(row) == revision
        with _session() as session:
            assert session.get(CategoryChoice, uuid.UUID(row)) is not None

    def test_a_split_is_still_refused(self, client: TestClient) -> None:
        row = _filed("rule")
        lines = [{"category": c, "amount": "-21.00"} for c in (UTILITIES, DINING)]
        _ok(client.put(f"/transactions/{row}/split", json={"lines": lines}))
        assert client.patch(f"/transactions/{row}", json={"category": UTILITIES}).status_code == 422

    @CONFIRMED
    @STATUSES
    def test_its_history_says_what_was_confirmed(
        self, client: TestClient, confirm: Callable[..., Any], status: str
    ) -> None:
        row = _filed("rule", status=status)
        confirm(client, row)
        latest = _ok(client.get(f"/transactions/{row}/history"))["changes"][0]
        assert (latest["label"], latest["detail"]) == ("Category set", "Utilities")
        assert (latest["category_source"], latest["actor"]["kind"]) == ("person", "person")


@CONFIRMED
class TestTheChoiceStays:
    def test_after_an_earlier_edit_is_undone(
        self, client: TestClient, confirm: Callable[..., Any]
    ) -> None:
        """Undo steps past the revision the choice was made on."""
        row = _filed("rule")
        receipt = _edit(client, row, {"payee": "City Power"})
        confirm(client, row)
        _undo(client, receipt)
        listed = {t["id"]: t["category_source"] for t in _register(client)}
        assert listed[row] == "person"
        _apply_rule(client, DINING)
        assert _category(client, row) == UTILITIES

    def test_after_a_later_edit_and_a_pruned_log(
        self, client: TestClient, confirm: Callable[..., Any]
    ) -> None:
        """The records are gone and the revision is not the confirmed one."""
        row = _filed("rule")
        confirm(client, row)
        _edit(client, row, {"payee": "City Power"})
        _prune_audit_log()
        _apply_rule(client, DINING)
        assert _category(client, row) == UTILITIES

    def test_a_match_after_a_pruned_log(
        self, client: TestClient, confirm: Callable[..., Any]
    ) -> None:
        row = _filed("rule")
        confirm(client, row)
        _prune_audit_log()
        entry = _entry(client, category=DINING)
        _ok(client.post("/matching/match", json={"expected_id": entry, "posted_id": row}))
        assert _category(client, row) == UTILITIES

    def test_when_a_match_is_undone(self, client: TestClient, confirm: Callable[..., Any]) -> None:
        """A category a match gave and the person then confirmed is theirs."""
        row, entry = _feed(), _entry(client)
        match = _ok(client.post("/matching/match", json={"expected_id": entry, "posted_id": row}))
        confirm(client, row)
        _ok(client.post(f"/matching/{match['id']}/unmatch"))
        assert _category(client, row) == UTILITIES

    @STATUSES
    def test_when_it_was_confirmed_before_the_match(
        self, client: TestClient, confirm: Callable[..., Any], status: str
    ) -> None:
        row = _filed("rule", status=status)
        confirm(client, row)
        entry = _entry(client, category=DINING)
        match = _ok(client.post("/matching/match", json={"expected_id": entry, "posted_id": row}))
        assert _category(client, row) == UTILITIES
        _ok(client.post(f"/matching/{match['id']}/unmatch"))
        _apply_rule(client, DINING)
        assert _category(client, row) == UTILITIES

    @STATUSES
    def test_no_automatic_link_takes_it(
        self, client: TestClient, confirm: Callable[..., Any], status: str
    ) -> None:
        row = _filed("rule", status=status)
        confirm(client, row)
        if status == "pending":
            _ok(client.post(f"/transactions/{row}/post"))
        assert _links() == (0, 1)
        assert _category(client, row) == UTILITIES

    def test_until_the_person_uncategorizes_it(
        self, client: TestClient, confirm: Callable[..., Any]
    ) -> None:
        row = _filed("rule")
        confirm(client, row)
        _patch(client, row, UNCATEGORIZED)
        assert _links() == (1, 0)

    @pytest.mark.parametrize("how", ["patch", "reviewed edit"])
    def test_a_taken_back_choice_is_not_automations(
        self, client: TestClient, confirm: Callable[..., Any], how: str
    ) -> None:
        """Uncategorized by the person, then filed the same by a rule: the
        rule's, so a later rule may replace it."""
        row = _filed("rule")
        confirm(client, row)
        if how == "patch":
            _patch(client, row, UNCATEGORIZED)
        else:
            _edit(client, row, {"category": UNCATEGORIZED})
        _apply_rule(client, UTILITIES)
        listed = {t["id"]: t["category_source"] for t in _register(client)}
        assert listed[row] == "rule"
        _apply_rule(client, DINING)
        assert _category(client, row) == DINING

    def test_undoing_the_edit_that_took_it_back(
        self, client: TestClient, confirm: Callable[..., Any]
    ) -> None:
        """The record is gone; the history still says who chose it."""
        row = _filed("rule")
        confirm(client, row)
        _undo(client, _edit(client, row, {"category": UNCATEGORIZED}))
        _apply_rule(client, DINING)
        assert _category(client, row) == UTILITIES

    def test_through_a_transfer_a_rule_forced(
        self, client: TestClient, confirm: Callable[..., Any]
    ) -> None:
        row = _filed("rule")
        confirm(client, row)
        _other_side()
        with _session() as session:
            transfer = categorize._apply_category(
                session,
                ledger.get_transaction(session, _live(row)),
                ledger.resolve_account(session, SAVINGS).id,
                provenance={"source": "rule"},
                actor_token_id=None,
                token=None,
            )
            session.commit()
            transfer_id = str(transfer.id)
        _ok(client.post(f"/transactions/{transfer_id}/unlink-transfer"))
        _apply_rule(client, DINING)
        assert _category(client, row) == UTILITIES


def _links() -> tuple[int, int]:
    """The other side arrives, worded as a transfer, and the automatic pass
    runs: (pairs it linked, cards it offered)."""
    _other_side("ONLINE TRANSFER")
    with _session() as session:
        stats = {
            **transfers.auto_link_pass(session),
            **transfers.sync_candidate_suggestions(session),
        }
        session.commit()
    return stats["transfers_auto_linked"], stats["transfer_pair_cards_created"]


@STATUSES
def test_a_category_nobody_chose_is_linked(client: TestClient, status: str) -> None:
    row = _filed("rule", status=status)
    if status == "pending":
        _ok(client.post(f"/transactions/{row}/post"))
    assert _links() == (1, 0)


def test_a_pending_row_a_person_refiled_and_posted_by_hand(client: TestClient) -> None:
    row = _filed("rule", status="pending")
    _patch(client, row, DINING)
    _ok(client.post(f"/transactions/{row}/post"))
    assert _links() == (0, 1)
    assert _category(client, row) == DINING


def test_a_pending_transfer_a_person_made_a_category_and_posted(client: TestClient) -> None:
    row = _filed("rule", status="pending")
    _patch(client, row, f"[{SAVINGS}]")
    body = {"category": UTILITIES, "account": CHECKING}
    _ok(client.patch(f"/transactions/{row}", json=body))
    _ok(client.post(f"/transactions/{row}/post"))
    assert _links() == (0, 1)


def test_a_category_a_reviewed_edit_gives_back_is_nobodys_choice(client: TestClient) -> None:
    """Changing the amount of a linked transfer takes its bank rows apart; the
    category the row gets back on the way was not named by anyone."""
    row = _filed("rule")
    _patch(client, row, f"[{SAVINGS}]")
    _patch(client, _other_side(), f"[{CHECKING}]")
    _edit(client, row, {"amount": "-40.00", "account": CHECKING}, remove_matches=True)
    with _session() as session:
        assert session.scalars(select(CategoryChoice.stable_id)).all() == []


def test_a_pending_split_a_person_removed_and_posted(client: TestClient) -> None:
    row = _filed("rule", status="pending")
    lines = [{"category": c, "amount": "-21.00"} for c in (UTILITIES, DINING)]
    _ok(client.put(f"/transactions/{row}/split", json={"lines": lines}))
    _ok(client.delete(f"/transactions/{row}/split", params={"category": UTILITIES}))
    _ok(client.post(f"/transactions/{row}/post"))
    assert _links() == (0, 1)


@CONFIRMED
def test_no_split_like_last_time_card(client: TestClient, confirm: Callable[..., Any]) -> None:
    from purser import splits

    split, row, other = _feed(days_ago=3), _filed("rule"), _filed("rule", amount="-43.00")
    lines = [{"category": c, "amount": "-21.00"} for c in (UTILITIES, DINING)]
    _ok(client.put(f"/transactions/{split}/split", json={"lines": lines}))
    confirm(client, row)
    with _session() as session:
        rows = splits._splittable_bank_rows(session, today() - timedelta(days=30))
        assert {str(r.stable_id) for r in rows} == {other}


class TestPayeeMemory:
    def test_confirming_old_rows_makes_theirs_the_latest_choice(self, client: TestClient) -> None:
        """Decision 212: the payee's latest choice files its next row."""
        old = [_filed("rule", amount=a) for a in ("-42.00", "-43.00")]
        _patch(client, _feed(amount="-44.00"), DINING)
        assert _remembered() == DINING
        _categorize(client, old, UTILITIES)
        assert _remembered() == UTILITIES

    def test_a_choice_that_is_no_longer_the_category_does_not_count(
        self, client: TestClient
    ) -> None:
        old = _filed("rule")
        _patch(client, old)
        _edit(client, old, {"category": DINING})
        _patch(client, _feed(amount="-44.00"), UTILITIES)
        assert _remembered() == UTILITIES


def _remembered() -> str | None:
    """The category a new row of the payee would be filed under."""
    with _session() as session:
        payee = session.scalars(select(Transaction.payee_id).where(Transaction.payee_id != None))  # noqa: E711
        account = ledger.resolve_account(session, CHECKING)
        category = categorize.payee_memory(session, payee.first(), account=account, inflow=False)
        return str(ledger.get_account(session, category).path) if category else None


def test_deleting_a_category_with_a_leftover_choice(client: TestClient) -> None:
    """A row filed elsewhere since does not keep the category from going."""
    spare = _ok(
        client.post(
            "/categories",
            json={"name": "Spare", "type": "category_expense", "path": "expenses.spare"},
        )
    )
    row = _filed("rule", status="pending")
    _patch(client, row, "expenses.spare")
    with _session() as session:  # automation files it elsewhere
        categorize._apply_category(
            session,
            ledger.get_transaction(session, _live(row)),
            ledger.resolve_account(session, DINING).id,
            provenance={"source": "rule"},
            actor_token_id=None,
            token=None,
        )
        session.commit()
    assert client.delete(f"/categories/{spare['id']}").status_code in (200, 204)
    with _session() as session:
        assert session.scalars(select(CategoryChoice.stable_id)).all() == []


def test_a_purge_forgets_the_choices_no_row_carries(client: TestClient) -> None:
    from purser.admin import account_delete

    kept, purged = _filed("rule"), _filed("rule", amount="-43.00")
    _categorize(client, [kept, purged], UTILITIES)
    with _session() as session:
        ids = session.scalars(
            select(Transaction.id).where(Transaction.stable_id == uuid.UUID(purged))
        ).all()
        account_delete.guarded_delete(session, list(ids))
        session.commit()
        assert session.scalars(select(CategoryChoice.stable_id)).all() == [uuid.UUID(kept)]


def test_importing_the_file_again_leaves_a_confirmed_row(client: TestClient) -> None:
    """A row's identity is what the file says, not its category: the second
    import adds nothing and the choice stands."""
    content = (
        "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
        "D1/5'26\nT-42.00\nPSynthetic Power\nLUtilities\n^\n"
    )
    body = {"content": content, "account_map": {"Checking": CHECKING}}
    assert _ok(client.post("/import/qif", json=body))["imported"] == 1
    (row,) = [r["id"] for r in _register(client)]
    revision = _live(row)
    _categorize(client, [row], UTILITIES)
    assert _ok(client.post("/import/qif", json=body))["imported"] == 0
    assert _live(row) == revision
    with _session() as session:
        found = session.get_one(Transaction, revision)
        assert hand_entries.category_source(session, found) == "person"
