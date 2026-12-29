"""A rejected pair stays rejected for a manual transaction, and the matcher
takes its own card back when the transaction no longer fits (issue #1638,
decision 472, DESIGN 5.4, 5.8 and 5.9).

A released match opens the entry again as a new row. What the person said
about the entry's other bank rows holds for that row too, whatever released
the match: the bank dropping a pending row, a reviewed edit, an unlinked
transfer or a person's undo, which rejects the pair it undoes as well.

Synthetic data only; dates come from the pinned clock (#533).
"""

import importlib
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

from purser import appsettings, matching, suggestions
from purser.models import Transaction
from tests.conftest import ADMIN_SETUP, reset_db, today
from tests.revision_rows import live_revision_id
from tests.test_auto_match import _recommend
from tests.test_entry_matching import BANK_TEXT, _run, _window
from tests.test_hand_entry_settlement import (
    CHECKING,
    SAVINGS,
    UTILITIES,
    _entry,
    _feed,
    _seed,
    _session,
)
from tests.test_matching import _imported


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    _seed(admin_client)


def _ok(resp: Any) -> Any:
    assert resp.status_code in (200, 201, 204), resp.text
    return resp.json() if resp.content else None


def _live() -> dict[str, dict[str, Any]]:
    """The live matches by the bank row that was fed in, whichever row its
    line goes on in."""
    with _session() as session:
        rows = session.execute(
            text(
                "SELECT m.id::text, m.expected_id::text, e.stable_id::text AS entry,"
                " t.stable_id::text AS bank, m.state, m.review_reason FROM matches m"
                " JOIN transactions t ON t.id = m.posted_id"
                " JOIN transactions e ON e.id = m.expected_id"
                " WHERE m.state IN ('proposed', 'confirmed')"
            )
        ).mappings()
        return {row["bank"]: dict(row) for row in rows}


def _cards(client: TestClient) -> dict[str, dict[str, Any]]:
    """The open match cards by the bank row each names."""
    cards = _ok(client.get("/suggestions", params={"kind": "match", "status": "open"}))
    return {card["draft"]["posted_id"]: card for card in cards}


def _decide(client: TestClient, card: dict[str, Any], decision: str) -> None:
    _ok(client.post(f"/suggestions/{card['id']}/decide", json={"decision": decision}))


def _bill(client: TestClient, amount: str = "-40.00") -> None:
    _ok(
        client.post(
            "/schedules",
            json={
                "account": CHECKING,
                "category": UTILITIES,
                "rrule": "FREQ=MONTHLY",
                "dtstart": today().isoformat(),
                "amount": amount,
                "payee": "Water Works",
            },
        )
    )


# --------------------------------------------------------------------------
# A rejection outlives the release of another match
# --------------------------------------------------------------------------


def _bank_drops(client: TestClient, match: dict[str, Any], bank: str) -> None:
    from purser.feed import reconcile

    with _session() as session:
        row = session.get_one(Transaction, uuid.UUID(live_revision_id(bank)))
        reconcile.void_pending(session, row, successor=None)
        session.commit()


def _reviewed_edit(client: TestClient, match: dict[str, Any], bank: str) -> None:
    from tests.test_historical_edits import apply, preview

    body = {"amount": "-25.00"}
    view = preview(client, bank, body)
    assert [m["id"] for m in view["remove_matches"]] == [match["id"]]
    _ok(apply(client, bank, body, view, remove_matches=True))


def _undo(client: TestClient, match: dict[str, Any], bank: str) -> None:
    _ok(client.post(f"/matching/{match['id']}/unmatch"))


@pytest.mark.parametrize(
    ("release", "status"),
    [(_bank_drops, "pending"), (_reviewed_edit, "posted"), (_undo, "posted")],
)
def test_a_rejection_outlives_the_release_of_another_match(
    seeded: None,
    client: TestClient,
    release: Callable[[TestClient, dict[str, Any], str], None],
    status: str,
) -> None:
    """Not this one, says the person of the first row; the second matches,
    and that match is released. The entry is open again as a new row, and the
    first bank row is still not its."""
    _entry(client, amount="-21.00", payee="Corner Cafe", days=-2)
    first = _feed(amount="-21.00", payee=BANK_TEXT, days_ago=1)
    second = _feed(amount="-21.00", payee=BANK_TEXT, status=status)
    _run(client)
    _decide(client, _cards(client)[first], "reject")
    assert _run(client)["auto_matched"] == 1
    match = _live()[second]
    assert match["state"] == "confirmed"

    release(client, match, second)
    for _ in range(2):
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"], stats["unmatched"]) == (0, 0, 1)
        assert _live() == {}
    # Another bank row of the amount is still the entry's.
    third = _feed(amount="-21.00", payee=BANK_TEXT)
    assert _run(client)["auto_matched"] == 1
    assert _live().keys() == {third}


def test_a_rejection_outlives_an_unlinked_transfer(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """The same for a transfer entered by hand, whose match goes because the
    person unlinks the bank transfer it was matched to."""
    _ok(
        client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": "200.00",
                "date": today().isoformat(),
                "status": "expected",
            },
        )
    )

    def linked(days_ago: int) -> tuple[str, set[str]]:
        day = today() - timedelta(days=days_ago)
        out = _imported(client, migrated_engine, CHECKING, "-200.00", day, payee="ONLINE XFER")
        into = _imported(client, migrated_engine, SAVINGS, "200.00", day, payee="ONLINE XFER")
        legs = {"outgoing_id": out, "incoming_id": into}
        merged = _ok(client.post("/matching/confirm-transfer", json=legs))
        return str(merged["merged_transaction_id"]), {out, into}

    _recommend(client)
    first, _ = linked(0)
    _run(client)
    _decide(client, _cards(client)[first], "reject")
    second, sides = linked(1)
    _run(client)
    _decide(client, _cards(client)[second], "accept")

    _ok(client.post(f"/transactions/{second}/unlink-transfer"))
    for _ in range(2):
        _run(client)
        # Unlinking says nothing about the entry, so a row it freed is asked
        # about; the transfer the person rejected is not.
        assert _live().keys() <= sides


# --------------------------------------------------------------------------
# A person's undo rejects the pair
# --------------------------------------------------------------------------


@pytest.mark.parametrize("by", ["person", "agent"])
def test_an_undone_match_is_not_made_again(seeded: None, client: TestClient, by: str) -> None:
    from tests.test_hand_entry_settlement import _agent_headers

    headers = _agent_headers(client) if by == "agent" else {}
    entry = _entry(client, amount="-21.00", payee="Corner Cafe", days=-1)
    bank = _feed(amount="-21.00", payee=BANK_TEXT)
    assert _run(client)["auto_matched"] == 1
    _ok(client.post(f"/matching/{_live()[bank]['id']}/unmatch", headers=headers))
    for _ in range(2):
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 0)
        assert _live() == {}

    # The person's later decision replaces it.
    _ok(client.post("/matching/match", json={"expected_id": entry, "posted_id": bank}))
    assert _live()[bank]["state"] == "confirmed"


def test_an_undone_match_of_an_uncleared_import_row_is_not_made_again(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    _imported(client, migrated_engine, CHECKING, "-120.00", today(), "CHECK 1042", "expected")
    bank = _feed(amount="-120.00", payee="CHECK 1042")
    assert _run(client)["auto_matched"] == 1
    _undo(client, _live()[bank], bank)
    _run(client)
    assert _live() == {}


def test_every_not_this_one_stands_through_the_apps_undo(seeded: None, client: TestClient) -> None:
    """What the apps do under Recommend: "Not this one" on the first row,
    Confirm the second, Undo that, and "Not this one" on it too."""
    _recommend(client)
    _entry(client, amount="-21.00", payee="Corner Cafe", days=-2)
    first = _feed(amount="-21.00", payee=BANK_TEXT, days_ago=1)
    second = _feed(amount="-21.00", payee=BANK_TEXT)
    _run(client)
    _decide(client, _cards(client)[first], "reject")
    _run(client)
    card = _cards(client)[second]
    _decide(client, card, "accept")
    _ok(client.post(f"/suggestions/{card['id']}/undo"))
    # The question is open again on the card it was on.
    assert _cards(client)[second]["id"] == card["id"]
    _decide(client, _cards(client)[second], "reject")
    for _ in range(2):
        assert _run(client)["proposed"] == 0
        assert _cards(client) == {}


@pytest.mark.parametrize("reopened", ["by an undo", "by the bank"])
def test_a_rejection_can_be_undone_after_the_entry_was_opened_again(
    seeded: None, client: TestClient, reopened: str
) -> None:
    """The card names the entry's earlier row. Undoing the rejection asks
    about the pair on the row the entry is now."""
    _entry(client, amount="-21.00", payee="Corner Cafe", days=-2)
    first = _feed(amount="-21.00", payee=BANK_TEXT, days_ago=1)
    second = _feed(amount="-21.00", payee=BANK_TEXT, status="pending")
    _run(client)
    card = _cards(client)[first]
    _decide(client, card, "reject")
    _run(client)
    match = _live()[second]
    if reopened == "by the bank":
        _bank_drops(client, match, second)
    else:
        _undo(client, match, second)
        (undone,) = [
            c
            for c in _ok(client.get("/suggestions", params={"kind": "match", "status": "rejected"}))
            if c["draft"]["posted_id"] == second
        ]
        _ok(client.post(f"/suggestions/{undone['id']}/undo"))
        assert _live()[second]["review_reason"] == "returned"
        _decide(client, _cards(client)[second], "reject")

    _ok(client.post(f"/suggestions/{card['id']}/undo"))
    assert _live()[first]["review_reason"] == "returned"
    _run(client)  # returned: only the person decides it
    _decide(client, _cards(client)[first], "accept")
    assert _live()[first]["state"] == "confirmed"


# --------------------------------------------------------------------------
# The matcher's own card goes when the entry no longer fits
# --------------------------------------------------------------------------


def _amount(client: TestClient, entry: str) -> None:
    _ok(client.patch(f"/transactions/{entry}", json={"amount": "-90.00"}))


def _date(client: TestClient, entry: str) -> None:
    before = (today() - timedelta(days=9)).isoformat()
    _ok(client.patch(f"/transactions/{entry}", json={"date": before}))


def _narrower(client: TestClient, entry: str) -> None:
    _window(client, 0)


@pytest.mark.parametrize("change", [_amount, _date, _narrower])
@pytest.mark.parametrize("imported", [False, True])
def test_a_card_on_a_row_the_entry_no_longer_fits_goes_to_the_bill(
    seeded: None,
    client: TestClient,
    migrated_engine: Engine,
    change: Callable[[TestClient, str], None],
    imported: bool,
) -> None:
    _recommend(client)
    day = today() - timedelta(days=1)
    entry = (
        _imported(client, migrated_engine, CHECKING, "-40.00", day, "CHECK 7", "expected")
        if imported
        else _entry(client, amount="-40.00", payee="Garden Shop", days=-1)
    )
    bank = _feed(amount="-40.00", payee="WATER WORKS")
    _run(client)
    card = _cards(client)[bank]
    assert _live()[bank]["expected_id"] == entry
    _bill(client)
    _run(client)
    assert _live()[bank]["expected_id"] == entry  # it fits both: one question

    change(client, entry)
    _run(client)
    assert _live()[bank]["expected_id"] != entry
    assert _ok(client.get(f"/suggestions/{card['id']}"))["status"] == "withdrawn"


def test_a_transfer_pointed_at_another_account_gives_up_its_card(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """The bank transfer on its card goes to the account it no longer names."""
    reserve = "assets.reserve"
    _ok(client.post("/accounts", json={"name": "Reserve", "type": "savings", "path": reserve}))
    _recommend(client)
    body = {
        "from_account": CHECKING,
        "to_account": SAVINGS,
        "amount": "200.00",
        "date": today().isoformat(),
        "status": "expected",
    }
    entry = _ok(client.post("/transactions/transfer", json=body))["id"]
    out = _imported(client, migrated_engine, CHECKING, "-200.00", today(), payee="ONLINE XFER")
    into = _imported(client, migrated_engine, SAVINGS, "200.00", today(), payee="ONLINE XFER")
    legs = {"outgoing_id": out, "incoming_id": into}
    linked = _ok(client.post("/matching/confirm-transfer", json=legs))["merged_transaction_id"]
    _run(client)
    card = _cards(client)[linked]

    for category in (UTILITIES, f"[{reserve}]"):  # no edit does it in one step
        _ok(
            client.patch(f"/transactions/{entry}", json={"category": category, "account": CHECKING})
        )
    assert _live()[linked]["state"] == "proposed"
    _run(client)
    assert _live() == {}
    assert _ok(client.get(f"/suggestions/{card['id']}"))["status"] == "withdrawn"


def test_a_withdrawn_card_is_no_rejection(seeded: None, client: TestClient) -> None:
    """The person can still match the two, and a fit again is asked again."""
    _recommend(client)
    entry = _entry(client, amount="-40.00", payee="Garden Shop")
    bank = _feed(amount="-40.00", payee=BANK_TEXT)
    _run(client)
    _amount(client, entry)
    _run(client)
    assert _live() == {}
    _ok(client.patch(f"/transactions/{entry}", json={"amount": "-40.00"}))
    _run(client)
    assert _live()[bank]["state"] == "proposed"
    _amount(client, entry)
    _run(client)
    _ok(client.post("/matching/match", json={"expected_id": entry, "posted_id": bank}))
    assert _live()[bank]["state"] == "confirmed"


def test_a_card_a_person_put_back_stays(seeded: None, client: TestClient) -> None:
    entry = _entry(client, amount="-40.00", payee="Garden Shop")
    bank = _feed(amount="-40.00", payee="WATER WORKS")
    assert _run(client)["auto_matched"] == 1
    _ok(client.post(f"/matching/{_live()[bank]['id']}/review"))
    _amount(client, entry)
    _bill(client)
    for _ in range(2):
        _run(client)
        assert _live()[bank]["review_reason"] == "returned"
    _decide(client, _cards(client)[bank], "accept")


# --------------------------------------------------------------------------
# Whatever happens in between
# --------------------------------------------------------------------------


SAID = ("reject", "undo", "undo")
STEPS = st.lists(
    st.tuples(
        st.sampled_from(["pass", "pass", "pass", "confirm", "drop", "amount", "date", *SAID]),
        st.integers(0, 3),
    ),
    min_size=4,
    max_size=14,
)


@settings(
    max_examples=15,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    entries=st.lists(st.integers(-6, 0), min_size=1, max_size=2),
    rows=st.lists(st.tuples(st.integers(0, 9), st.booleans()), min_size=2, max_size=4),
    bill=st.booleans(),
    recommend=st.booleans(),
    steps=STEPS,
)
def test_no_pair_comes_back_and_every_card_fits(
    migrated_engine: Engine,
    client: TestClient,
    entries: list[int],
    rows: list[tuple[int, bool]],
    bill: bool,
    recommend: bool,
    steps: list[tuple[str, int]],
) -> None:
    """Rejections, undos, confirmations, pending rows the bank drops and
    edits, in any order between passes: a pair the person said no to is never
    matched or asked about again, and a manual transaction's card is always
    on a bank row it fits."""
    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code in (200, 201)
    _seed(client)
    if recommend:
        _recommend(client)
    if bill:
        _bill(client, "-21.00")
    typed = [_entry(client, amount="-21.00", payee="Corner Cafe", days=d) for d in entries]
    amounts = dict.fromkeys(typed, "-21.00")
    pending = {
        _feed(
            amount="-21.00",
            payee=BANK_TEXT,
            days_ago=days_ago,
            status="pending" if is_pending else "posted",
        ): is_pending
        for days_ago, is_pending in rows
    }
    refused: set[tuple[str, str]] = set()

    for step, which in [*steps, ("pass", 0)]:
        live = sorted(_live().values(), key=lambda m: m["bank"])
        asked = [m for m in live if m["state"] == "proposed"]
        made = [m for m in live if m["state"] == "confirmed"]
        waiting = [e for e in typed if e not in {m["entry"] for m in made}]
        if step == "pass":
            _run(client)
            with _session() as session:
                for match in _live().values():
                    assert (match["entry"], match["bank"]) not in refused
                    if match["entry"] in amounts and match["state"] == "proposed":
                        assert matching._entry_fits_row(
                            matching._load_tx(session, uuid.UUID(match["expected_id"])),
                            session.get_one(
                                Transaction, uuid.UUID(live_revision_id(match["bank"]))
                            ),
                            appsettings.entry_match_days(),
                        )
        elif step == "reject" and asked:
            match = asked[which % len(asked)]
            _ok(client.post(f"/matching/{match['id']}/reject"))
            refused.add((match["entry"], match["bank"]))
        elif step == "confirm" and asked:
            _ok(client.post(f"/matching/{asked[which % len(asked)]['id']}/confirm"))
        elif step == "undo" and made:
            match = made[which % len(made)]
            _undo(client, match, match["bank"])
            refused.add((match["entry"], match["bank"]))
        elif step == "drop" and (left := [r for r, is_pending in pending.items() if is_pending]):
            row = left[which % len(left)]
            _bank_drops(client, {}, row)
            pending[row] = False
        elif step == "amount" and waiting:
            entry = waiting[which % len(waiting)]
            amounts[entry] = "-34.00" if amounts[entry] == "-21.00" else "-21.00"
            _ok(client.patch(f"/transactions/{entry}", json={"amount": amounts[entry]}))
        elif step == "date" and waiting:
            entry = waiting[which % len(waiting)]
            day = (today() - timedelta(days=3 * which)).isoformat()
            _ok(client.patch(f"/transactions/{entry}", json={"date": day}))


# --------------------------------------------------------------------------
# Migration 0157: the memory from before
# --------------------------------------------------------------------------


@pytest.fixture
def keyed_by_row(monkeypatch: pytest.MonkeyPatch) -> Callable[[Engine], None]:
    """Cards are keyed as before 0157 until the returned function upgrades
    the database: the migration only changes data, so the schema is right."""
    new = suggestions._match_slot_prefix
    monkeypatch.setattr(
        suggestions,
        "_match_slot_prefix",
        lambda entry: new(entry) if entry.schedule_id else f"match:tx:{entry.id}:",
    )

    def upgrade(engine: Engine) -> None:
        monkeypatch.setattr(suggestions, "_match_slot_prefix", new)
        module = importlib.import_module("migrations.versions.0157_rejections_outlive_the_entry")
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            module.upgrade()

    return upgrade


def _keys() -> dict[str, str]:
    with _session() as session:
        return dict(
            session.execute(
                text("SELECT fingerprint, status FROM suggestions WHERE kind = 'match'")
            )
            .tuples()
            .all()
        )


def _audited(client: TestClient, action: str) -> list[dict[str, Any]]:
    rows = _ok(client.get("/audit", params={"action": action, "limit": 200}))["items"]
    return [row for row in rows if row["before_after"]["after"].get("reason") == "rejected_before"]


def test_the_migration_keeps_a_rejection_made_after_an_unlink(
    seeded: None,
    client: TestClient,
    migrated_engine: Engine,
    keyed_by_row: Callable[[Engine], None],
) -> None:
    """The entry was linked into a transfer and unlinked, so it came back as
    a new row with no released match, and the rejection named that row."""
    _recommend(client)
    entry = _entry(client, amount="-21.00", payee="Corner Cafe")
    other = _imported(client, migrated_engine, SAVINGS, "21.00", today(), payee="DEPOSIT")
    legs = {"outgoing_id": entry, "incoming_id": other}
    linked = _ok(client.post("/matching/confirm-transfer", json=legs))["merged_transaction_id"]
    _ok(client.post(f"/transactions/{linked}/unlink-transfer"))
    bank = _feed(amount="-21.00", payee=BANK_TEXT)
    _run(client)
    card = _cards(client)[bank]
    _decide(client, card, "reject")
    assert _keys().keys() != {f"match:tx:{entry}:{bank}"}  # named by the newer row

    keyed_by_row(migrated_engine)
    assert _keys() == {f"match:tx:{entry}:{bank}": "rejected"}
    for _ in range(2):
        assert _run(client)["proposed"] == 0
    _ok(client.put("/config", json={"auto_match": "when_certain"}))
    for _ in range(2):
        assert _run(client)["auto_matched"] == 0
        assert _live() == {}
    _ok(client.post(f"/suggestions/{card['id']}/undo"))
    assert _live()[bank]["review_reason"] == "returned"


def test_the_migration_keeps_confirm_undo_not_this_one(
    seeded: None,
    client: TestClient,
    migrated_engine: Engine,
    keyed_by_row: Callable[[Engine], None],
) -> None:
    """The accepted card has the key the rejection needs."""
    _recommend(client)
    entry = _entry(client, amount="-21.00", payee="Corner Cafe")
    bank = _feed(amount="-21.00", payee=BANK_TEXT)
    _run(client)
    card = _cards(client)[bank]
    _decide(client, card, "accept")
    _ok(client.post(f"/suggestions/{card['id']}/undo"))
    _decide(client, _cards(client)[bank], "reject")
    key = f"match:tx:{entry}:{bank}"
    before = _keys()
    assert before[key] == "accepted" and sorted(before.values()) == ["accepted", "rejected"]

    keyed_by_row(migrated_engine)
    after = _keys()
    assert after[key] == "rejected" and sorted(after.values()) == ["accepted", "rejected"]
    _ok(client.put("/config", json={"auto_match": "when_certain"}))
    for _ in range(2):
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 0)
    # And the rejection can still be undone.
    (rejected,) = _ok(client.get("/suggestions", params={"kind": "match", "status": "rejected"}))
    _ok(client.post(f"/suggestions/{rejected['id']}/undo"))
    assert _cards(client).keys() == {bank}


def test_the_migration_closes_a_question_already_answered(
    seeded: None,
    client: TestClient,
    migrated_engine: Engine,
    keyed_by_row: Callable[[Engine], None],
) -> None:
    """The entry was opened again after the bank dropped its row, and the
    matcher asked a second time about the pair the person had rejected."""
    _recommend(client)
    _entry(client, amount="-21.00", payee="Corner Cafe", days=-2)
    first = _feed(amount="-21.00", payee=BANK_TEXT, days_ago=1)
    second = _feed(amount="-21.00", payee=BANK_TEXT, status="pending")
    _run(client)
    _decide(client, _cards(client)[first], "reject")
    _run(client)
    _decide(client, _cards(client)[second], "accept")
    _bank_drops(client, _live()[second], second)
    _run(client)
    assert _live().keys() == {first}
    match, card = _live()[first], _cards(client)[first]

    keyed_by_row(migrated_engine)
    assert _live() == {} and _cards(client) == {}
    # Closed with the audit rows a pass writes, by the system.
    (rescinded,), (withdrawn,) = (
        _audited(client, "match.rescind"),
        _audited(client, "suggestion.withdraw"),
    )
    assert (rescinded["entity_id"], withdrawn["entity_id"]) == (match["id"], card["id"])
    assert (rescinded["actor_token_id"], withdrawn["actor_token_id"]) == (None, None)
    assert rescinded["before_after"]["after"]["expected_id"] == match["expected_id"]
    assert withdrawn["before_after"]["before"] == {"status": "open"}
    _run(client)
    assert _live() == {} and _cards(client) == {}


def test_a_question_asked_again_on_a_corrected_row_goes_at_the_next_pass(
    seeded: None,
    client: TestClient,
    migrated_engine: Engine,
    keyed_by_row: Callable[[Engine], None],
) -> None:
    """As above, but the bank row got another category in between, so the
    second card names its correction. The pass follows the bank line."""
    _recommend(client)
    _entry(client, amount="-21.00", payee="Corner Cafe", days=-2)
    first = _feed(amount="-21.00", payee=BANK_TEXT, days_ago=1)
    second = _feed(amount="-21.00", payee=BANK_TEXT, status="pending")
    _run(client)
    _decide(client, _cards(client)[first], "reject")
    _run(client)
    _decide(client, _cards(client)[second], "accept")
    _bank_drops(client, _live()[second], second)
    _ok(client.patch(f"/transactions/{first}", json={"category": UTILITIES}))
    assert live_revision_id(first) != first
    _run(client)
    match = _live()[first]

    keyed_by_row(migrated_engine)
    for _ in range(2):
        _run(client)
        assert _live() == {} and _cards(client) == {}
    assert [row["entity_id"] for row in _audited(client, "match.rescind")] == [match["id"]]


def test_the_migration_leaves_a_schedules_cards(
    seeded: None,
    client: TestClient,
    migrated_engine: Engine,
    keyed_by_row: Callable[[Engine], None],
) -> None:
    """A scheduled transaction's cards are named by its slot already: one
    rejected after its match was undone, and one still open."""
    _recommend(client)
    _bill(client)
    first = _feed(amount="-40.00", payee="WATER WORKS", days_ago=1)
    _run(client)
    card = _cards(client)[first]
    _decide(client, card, "accept")
    _ok(client.post(f"/suggestions/{card['id']}/undo"))
    _decide(client, _cards(client)[first], "reject")
    second = _feed(amount="-40.00", payee="WATER WORKS")
    _run(client)
    assert _cards(client).keys() == {second}
    before = (_keys(), _live(), _cards(client))
    assert sorted(before[0].values()) == ["open", "rejected"]
    assert all(key.startswith("match:slot:") for key in before[0])

    keyed_by_row(migrated_engine)
    assert (_keys(), _live(), _cards(client)) == before
    assert _audited(client, "match.rescind") == [] == _audited(client, "suggestion.withdraw")
    _run(client)
    assert (_keys(), _live()) == before[:2]


@pytest.mark.parametrize("asked_by", ["person", "matcher"])
def test_the_migration_keeps_an_open_question_open(
    seeded: None,
    client: TestClient,
    migrated_engine: Engine,
    keyed_by_row: Callable[[Engine], None],
    asked_by: str,
) -> None:
    """The pair was confirmed on the entry's first row and is a question on
    its second: put back by the person, or asked again by the matcher."""
    _recommend(client)
    _entry(client, amount="-21.00", payee="Corner Cafe")
    bank = _feed(amount="-21.00", payee=BANK_TEXT)
    _run(client)
    card = _cards(client)[bank]
    _decide(client, card, "accept")
    if asked_by == "person":
        _ok(client.post(f"/suggestions/{card['id']}/undo"))
    else:
        with _session() as session:
            match = matching.get_match(session, uuid.UUID(_live()[bank]["id"]))
            matching.release_settlement(session, match=match, actor_token_id=None)
            session.commit()
        _run(client)
    question = _cards(client)[bank]
    assert question["id"] != card["id"]

    keyed_by_row(migrated_engine)
    assert _cards(client)[bank]["id"] == question["id"]
    _run(client)
    assert _cards(client)[bank]["id"] == question["id"]
    _decide(client, _cards(client)[bank], "accept")


def test_the_migration_leaves_an_entry_never_opened_again(
    seeded: None,
    client: TestClient,
    migrated_engine: Engine,
    keyed_by_row: Callable[[Engine], None],
) -> None:
    _recommend(client)
    _entry(client, amount="-21.00", payee="Corner Cafe")
    bank = _feed(amount="-21.00", payee=BANK_TEXT)
    _run(client)
    _decide(client, _cards(client)[bank], "reject")
    before = _keys()
    keyed_by_row(migrated_engine)
    assert _keys() == before
