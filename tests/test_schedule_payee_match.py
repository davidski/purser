"""A schedule can name the bank's payee text (issue #1186, DESIGN decision 224).

``payee_match`` is ``automatic`` (payee similarity, the default), ``equals``
or ``contains`` with ``payee_match_texts``. Bank text and rule text are
compared normalized; ``equals`` is the row's payee or its description,
``contains`` a whole-word run in either. Once set the rule is mandatory: a
bank row that fails it is no candidate for the schedule's occurrences (auto
tier, rule path or proposal), and a row that passes agrees on who. A row
sharing the occurrence's counterparty still needs matching bank text.
Changing the rule withdraws open machine proposals whose row fails it.

Synthetic data only. Weekly schedules give several occurrences inside the
materialization horizon; occurrences start at the test clock's today.
"""

from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from tests.conftest import today
from tests.revision_rows import live_revision_id
from tests.test_amount_option import NEW, OLD, PAYEE, _charge, _match_cards, _run, _schedule
from tests.test_auto_match import _recommend
from tests.test_matching import _imported
from tests.test_mcp import LiveServer, _mcp_call

CHECKING, SAVINGS = "assets.checking", "assets.savings"
# The bank's own text for the charge: nothing like the schedule's payee.
BANK = "ACH DEBIT 0042 XSTRM MEDIA"


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    for path, body in (
        ("/accounts", {"name": "Checking", "type": "checking", "path": CHECKING}),
        ("/accounts", {"name": "Savings", "type": "savings", "path": SAVINGS}),
        (
            "/categories",
            {"name": "Streaming", "type": "category_expense", "path": "expenses.streaming"},
        ),
    ):
        resp = admin_client.post(path, json=body)
        assert resp.status_code == 201, resp.text


def _bank(client: TestClient, engine: Engine, schedule: dict[str, Any], payee: str = BANK) -> str:
    """The first occurrence's charge as the bank words it."""
    on = date.fromisoformat(schedule["instances"][0]["date"])
    return _imported(client, engine, CHECKING, OLD, on, payee=payee)


def _matches(engine: Engine, expected_id: str) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id::text, posted_id::text, state, review_reason, auto_rule, "
                "decided_by::text FROM matches WHERE expected_id = :e ORDER BY created_at, id"
            ),
            {"e": expected_id},
        ).mappings()
        return [dict(r) for r in rows]


def _patch(client: TestClient, schedule: dict[str, Any], **fields: Any) -> dict[str, Any]:
    resp = client.patch(f"/schedules/{schedule['id']}", json=fields)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _first(schedule: dict[str, Any]) -> str:
    return str(schedule["instances"][0]["transaction_id"])


# --------------------------------------------------------------------------
# The fields: default, validation, what is kept
# --------------------------------------------------------------------------


class TestTheFields:
    def test_a_schedule_starts_automatic(self, seeded: None, client: TestClient) -> None:
        schedule = _schedule(client)
        assert (schedule["payee_match"], schedule["payee_match_texts"]) == ("automatic", [])
        (listed,) = client.get("/schedules").json()
        assert (listed["payee_match"], listed["payee_match_texts"]) == ("automatic", [])

    def test_a_rule_is_kept_as_typed(self, seeded: None, client: TestClient) -> None:
        schedule = _schedule(
            client, payee_match="contains", payee_match_texts=[{"text": "  XSTRM Media "}]
        )
        assert (schedule["payee_match"], schedule["payee_match_texts"]) == (
            "contains",
            [{"text": "XSTRM Media", "anywhere": False}],
        )

    @pytest.mark.parametrize(
        "fields",
        [
            {"payee_match": "equals"},
            {"payee_match": "contains", "payee_match_texts": [{"text": ""}]},
            {"payee_match": "contains", "payee_match_texts": [{"text": " -- !! "}]},
            {"payee_match": "automatic", "payee_match_texts": [{"text": "xstrm"}]},
            {"payee_match_texts": [{"text": "xstrm"}]},
            {"payee_match": "starts_with", "payee_match_texts": [{"text": "xstrm"}]},
            {"payee_match": "equals", "payee_match_texts": [{"text": "x" * 201}]},
        ],
    )
    def test_a_rule_that_could_match_nothing_is_refused(
        self, seeded: None, client: TestClient, fields: dict[str, Any]
    ) -> None:
        body = {
            "account": CHECKING,
            "category": "expenses.streaming",
            "rrule": "FREQ=WEEKLY",
            "amount": OLD,
            "payee": PAYEE,
            **fields,
        }
        assert client.post("/schedules", json=body).status_code == 422
        assert client.get("/schedules").json() == []
        schedule = _schedule(client)
        resp = client.patch(f"/schedules/{schedule['id']}", json=fields)
        assert resp.status_code == 422, resp.text
        kept = client.get(f"/schedules/{schedule['id']}").json()
        assert (kept["payee_match"], kept["payee_match_texts"]) == ("automatic", [])

    def test_an_update_changes_only_what_is_sent(self, seeded: None, client: TestClient) -> None:
        schedule = _schedule(
            client, payee_match="equals", payee_match_texts=[{"text": "XSTRM Media"}]
        )
        mode_only = _patch(client, schedule, payee_match="contains")
        assert (mode_only["payee_match"], mode_only["payee_match_texts"]) == (
            "contains",
            [{"text": "XSTRM Media", "anywhere": False}],
        )
        text_only = _patch(client, schedule, payee_match_texts=[{"text": "0042 xstrm"}])
        assert (text_only["payee_match"], text_only["payee_match_texts"]) == (
            "contains",
            [{"text": "0042 xstrm", "anywhere": False}],
        )
        untouched = _patch(client, schedule, memo="family plan")
        assert (untouched["payee_match"], untouched["payee_match_texts"]) == (
            "contains",
            [{"text": "0042 xstrm", "anywhere": False}],
        )
        cleared = _patch(client, schedule, payee_match="automatic")
        assert (cleared["payee_match"], cleared["payee_match_texts"]) == ("automatic", [])

    def test_the_change_is_audited(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import db
        from purser.models import AuditLog

        schedule = _schedule(client)
        _patch(client, schedule, payee_match="contains", payee_match_texts=[{"text": "xstrm"}])
        with db.get_sessionmaker()() as session:
            entry = (
                session.query(AuditLog)
                .filter(AuditLog.action == "schedule.update")
                .order_by(AuditLog.seq.desc())
                .first()
            )
            assert entry is not None
            change = entry.before_after
        assert (change["before"]["payee_match"], change["before"]["payee_match_texts"]) == (
            "automatic",
            None,
        )
        assert (change["after"]["payee_match"], change["after"]["payee_match_texts"]) == (
            "contains",
            [{"text": "xstrm", "anywhere": False}],
        )

    def test_a_proposal_carries_its_rule(self, seeded: None, client: TestClient) -> None:
        proposed = client.post(
            "/schedules",
            json={
                "account": CHECKING,
                "category": "expenses.streaming",
                "rrule": "FREQ=WEEKLY",
                "dtstart": today().isoformat(),
                "amount": OLD,
                "payee": PAYEE,
                "payee_match": "contains",
                "payee_match_texts": [{"text": "xstrm"}],
                "propose": True,
            },
        )
        assert proposed.status_code == 201, proposed.text
        (card,) = client.get("/suggestions", params={"kind": "schedule"}).json()
        accepted = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert accepted.status_code == 200, accepted.text
        (schedule,) = client.get("/schedules").json()
        assert (schedule["payee_match"], schedule["payee_match_texts"]) == (
            "contains",
            [{"text": "xstrm", "anywhere": False}],
        )


# --------------------------------------------------------------------------
# The matcher
# --------------------------------------------------------------------------


class TestARowThatPasses:
    def test_automatic_only_proposes_a_row_the_bank_words_differently(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """The case the rule is for: the same amount on the same day, and a
        payee nothing like the schedule's, is a review every time."""
        schedule = _schedule(client)
        _bank(client, migrated_engine, schedule)
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 1), stats
        (match,) = _matches(migrated_engine, _first(schedule))
        assert match["review_reason"] == "payee"

    @pytest.mark.parametrize(
        ("mode", "rule_text"),
        [
            ("contains", "xstrm media"),
            ("contains", "0042"),
            ("equals", "ach debit 0042 xstrm media"),
        ],
    )
    def test_it_agrees_on_who_and_settles(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        mode: str,
        rule_text: str,
    ) -> None:
        schedule = _schedule(client, payee_match=mode, payee_match_texts=[{"text": rule_text}])
        row = _bank(client, migrated_engine, schedule)
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (1, 0), stats
        (match,) = _matches(migrated_engine, _first(schedule))
        assert (match["state"], match["posted_id"]) == ("confirmed", row)

    def test_an_estimated_schedule_settles_it_by_its_rule_path(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """An estimate never reaches the auto tier; the schedule's path needs
        the payee to agree, which a passing row does."""
        schedule = _schedule(
            client,
            amount_type="estimated",
            estimate_basis="last",
            payee_match="contains",
            payee_match_texts=[{"text": "xstrm"}],
        )
        on = date.fromisoformat(schedule["instances"][0]["date"])
        row = _imported(client, migrated_engine, CHECKING, "-18.40", on, payee=BANK)
        stats = _run(client)
        assert (stats["rule_confirmed"], stats["proposed"]) == (1, 0), stats
        (match,) = _matches(migrated_engine, _first(schedule))
        assert (match["state"], match["posted_id"], match["auto_rule"]) == ("confirmed", row, "any")

    def test_under_recommend_it_is_a_recommendation(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _recommend(client)
        schedule = _schedule(client, payee_match="contains", payee_match_texts=[{"text": "xstrm"}])
        _bank(client, migrated_engine, schedule)
        assert _run(client)["proposed"] == 1
        (match,) = _matches(migrated_engine, _first(schedule))
        assert (match["state"], match["review_reason"]) == ("proposed", "recommend")


class TestARowTheRuleDoesNotName:
    @pytest.mark.parametrize(
        ("mode", "rule_text"),
        [
            ("equals", "Example Streaming Inc"),
            ("contains", "stream"),  # a word inside a word is not a match
            ("contains", "example power"),
        ],
    )
    def test_it_is_a_question_at_the_scheduled_amount(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        mode: str,
        rule_text: str,
    ) -> None:
        """The bank row carries the schedule's very payee, amount and date:
        automatic settles it, a rule that does not name it asks."""
        schedule = _schedule(client, payee_match=mode, payee_match_texts=[{"text": rule_text}])
        _charge(client, migrated_engine, schedule, 0, OLD)
        stats = _run(client)
        assert (stats["auto_matched"], stats["rule_confirmed"], stats["proposed"]) == (0, 0, 1)
        (match,) = _matches(migrated_engine, _first(schedule))
        assert (match["state"], match["review_reason"]) == ("proposed", "payee")

    def test_the_same_row_settles_under_automatic(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        _charge(client, migrated_engine, schedule, 0, OLD)
        assert _run(client)["auto_matched"] == 1

    def test_an_estimated_schedule_does_not_take_it_at_another_amount(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(
            client,
            amount_type="estimated",
            estimate_basis="last",
            payee_match="equals",
            payee_match_texts=[{"text": "Another Vendor"}],
        )
        _charge(client, migrated_engine, schedule, 0, "-18.40")
        stats = _run(client)
        assert (stats["rule_confirmed"], stats["proposed"], stats["unmatched"] > 0) == (0, 0, True)

    def test_it_takes_the_passing_row_and_leaves_the_likelier_looking_one(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, payee_match="contains", payee_match_texts=[{"text": "xstrm"}])
        _charge(client, migrated_engine, schedule, 0, OLD)  # the schedule's payee, not the rule's
        named = _bank(client, migrated_engine, schedule)
        assert _run(client)["auto_matched"] == 1
        (match,) = _matches(migrated_engine, _first(schedule))
        assert match["posted_id"] == named

    def test_a_row_it_refuses_is_no_rival_for_another_schedule(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Two schedules of one amount on one day from one payee: under
        automatic each makes the other's row a review. Once the second names
        its own bank text, it does not meet the first schedule's row, so it
        competes for nothing."""
        first = _schedule(client)
        second = _schedule(client, memo="Second plan")
        _charge(client, migrated_engine, first, 0, OLD)
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 1), stats

        # Naming the second schedule's bank text withdraws nothing of the
        # first's, and frees the first's row from the contest.
        _patch(
            client, second, payee_match="equals", payee_match_texts=[{"text": "Plus Media Group"}]
        )
        _run(client)
        (match,) = [
            m for m in _matches(migrated_engine, _first(first)) if m["state"] == "confirmed"
        ]
        assert match["state"] == "confirmed"
        assert [
            m["state"]
            for m in _matches(migrated_engine, _first(second))
            if m["state"] != "rejected"
        ] == []


class TestTransferPayeeRules:
    def _transfer_schedule(self, client: TestClient, **fields: Any) -> dict[str, Any]:
        resp = client.post(
            "/schedules",
            json={
                "account": CHECKING,
                "counterparty_account": SAVINGS,
                "rrule": "FREQ=WEEKLY",
                "dtstart": today().isoformat(),
                "amount": "-200.00",
                "autopost_policy": "wait_for_match",
                "memo": "Weekly saving",
                **fields,
            },
        )
        assert resp.status_code == 201, resp.text
        return dict(client.get(f"/schedules/{resp.json()['id']}").json())

    def test_a_transfer_without_matching_bank_text_stays_unmatched(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """A transfer between the schedule's two accounts carries no bank
        text to satisfy the explicit rule."""
        schedule = self._transfer_schedule(
            client, payee_match="contains", payee_match_texts=[{"text": "online banking transfer"}]
        )
        merged = client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": "200.00",
                "date": schedule["instances"][0]["date"],
                "status": "posted",
            },
        )
        assert merged.status_code == 201, merged.text
        result = _run(client)
        assert (result["auto_matched"], result["proposed"]) == (0, 0)
        assert not _matches(migrated_engine, _first(schedule))

    @pytest.mark.parametrize("matches_rule", [True, False])
    def test_transfer_schedule_requires_bank_text_to_vouch_for_a_pair(
        self, seeded: None, client: TestClient, migrated_engine: Engine, matches_rule: bool
    ) -> None:
        schedule = self._transfer_schedule(
            client, payee_match="contains", payee_match_texts=[{"text": "payroll savings"}]
        )
        on = date.fromisoformat(schedule["instances"][0]["date"])
        _imported(
            client,
            migrated_engine,
            CHECKING,
            "-200.00",
            on,
            payee="PAYROLL SAVINGS 123" if matches_rule else "PAYROLL ABC 123",
        )
        _imported(client, migrated_engine, SAVINGS, "200.00", on, payee="Deposit")
        _run(client)
        matches = _matches(migrated_engine, _first(schedule))
        assert any(m["state"] == "confirmed" for m in matches) is matches_rule

    def test_a_one_sided_bank_row_is_still_judged(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = self._transfer_schedule(
            client, payee_match="contains", payee_match_texts=[{"text": "online banking transfer"}]
        )
        on = date.fromisoformat(schedule["instances"][0]["date"])
        _imported(client, migrated_engine, CHECKING, "-200.00", on, payee="WEEKLY SAVING")
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 1), stats
        (asked,) = _matches(migrated_engine, _first(schedule))
        assert asked["review_reason"] == "payee"

        named = _imported(
            client, migrated_engine, CHECKING, "-200.00", on, payee="ONLINE BANKING TRANSFER 77"
        )
        stats = _run(client)
        assert stats["auto_matched"] + stats["proposed"] == 1, stats
        (match,) = (
            m for m in _matches(migrated_engine, _first(schedule)) if m["state"] != "rejected"
        )
        assert match["posted_id"] == named


class TestSettingTheRuleReDecidesOpenProposals:
    def _proposed(
        self, client: TestClient, engine: Engine, amount: str = OLD, **fields: Any
    ) -> tuple[dict[str, Any], str, dict[str, Any]]:
        """An automatic schedule whose first occurrence holds a machine
        proposal on the bank's differently worded row."""
        schedule = _schedule(client, **fields)
        on = date.fromisoformat(schedule["instances"][0]["date"])
        row = _imported(client, engine, CHECKING, amount, on, payee=BANK)
        assert _run(client)["proposed"] == 1
        (match,) = _matches(engine, _first(schedule))
        assert (match["state"], match["posted_id"]) == ("proposed", row)
        return schedule, row, match

    def test_a_proposal_whose_row_fails_the_rule_is_withdrawn(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import db
        from purser.models import AuditLog

        schedule, row, match = self._proposed(
            client,
            migrated_engine,
            NEW,
            payee_match="contains",
            payee_match_texts=[{"text": "xstrm"}],
        )
        assert match["review_reason"] == "price_changed"
        assert len(_match_cards(client)) == 1
        _patch(
            client,
            schedule,
            payee_match="equals",
            payee_match_texts=[{"text": "Example Streaming"}],
        )

        (withdrawn,) = _matches(migrated_engine, _first(schedule))
        # Withdrawn, not rejected by a person: no decider, no rejection memory.
        assert (withdrawn["id"], withdrawn["state"], withdrawn["decided_by"]) == (
            match["id"],
            "rejected",
            None,
        )
        assert _match_cards(client) == []
        with db.get_sessionmaker()() as session:
            audit = (
                session.query(AuditLog)
                .filter(AuditLog.action == "match.rescind")
                .order_by(AuditLog.seq.desc())
                .first()
            )
            assert audit is not None
            assert audit.before_after["after"]["reason"] == "criteria_not_met"
        # The row is free again, and not suggested for this schedule.
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 0), stats
        # Named again it is proposed again: a withdrawal left no memory.
        _patch(client, schedule, payee_match="contains", payee_match_texts=[{"text": "xstrm"}])
        assert _run(client)["proposed"] == 1
        assert _matches(migrated_engine, _first(schedule))[-1]["posted_id"] == row

    def test_a_proposal_whose_row_passes_the_rule_settles_at_once(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule, row, match = self._proposed(client, migrated_engine)
        _patch(
            client, schedule, payee_match="contains", payee_match_texts=[{"text": "xstrm media"}]
        )
        (settled,) = _matches(migrated_engine, _first(schedule))
        assert (settled["id"], settled["state"], settled["posted_id"]) == (
            match["id"],
            "confirmed",
            row,
        )
        assert _match_cards(client) == []

    def test_under_recommend_the_failing_one_goes_and_the_passing_one_waits(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _recommend(client)
        schedule, _row, match = self._proposed(
            client,
            migrated_engine,
            NEW,
            payee_match="contains",
            payee_match_texts=[{"text": "0042"}],
        )
        _patch(
            client, schedule, payee_match="contains", payee_match_texts=[{"text": "xstrm media"}]
        )
        (kept,) = _matches(migrated_engine, _first(schedule))
        assert (kept["id"], kept["state"]) == (match["id"], "proposed")

        _patch(
            client,
            schedule,
            payee_match="equals",
            payee_match_texts=[{"text": "Example Streaming"}],
        )
        (gone,) = _matches(migrated_engine, _first(schedule))
        assert (gone["id"], gone["state"]) == (match["id"], "rejected")

    def test_a_new_payee_alone_decides_the_waiting_proposal(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """ "Looks like the payee" compares the schedule's payee, so changing
        it changes the criterion: the waiting proposal is matched at once."""
        schedule, row, match = self._proposed(client, migrated_engine)
        assert match["review_reason"] == "payee"
        _patch(client, schedule, payee="Xstrm Media")
        (settled,) = _matches(migrated_engine, _first(schedule))
        assert (settled["id"], settled["state"], settled["posted_id"]) == (
            match["id"],
            "confirmed",
            row,
        )

    def test_a_withdrawn_occurrence_takes_the_row_the_rule_names_in_the_same_request(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Two rows on the day: the proposal sits on one the new rule
        refuses, and the other is the one it names."""
        _recommend(client)
        schedule = _schedule(client)
        on = date.fromisoformat(schedule["instances"][0]["date"])
        named = _imported(client, migrated_engine, CHECKING, OLD, on, payee="XSTRM MEDIA 0042")
        other = _imported(
            client, migrated_engine, CHECKING, OLD, on - timedelta(days=1), payee=PAYEE
        )
        _run(client)
        (first,) = _matches(migrated_engine, _first(schedule))
        assert (first["posted_id"], first["state"]) == (other, "proposed")

        _patch(client, schedule, payee_match="contains", payee_match_texts=[{"text": "xstrm"}])
        states = {m["posted_id"]: m["state"] for m in _matches(migrated_engine, _first(schedule))}
        assert states == {other: "rejected", named: "proposed"}

    def test_a_pair_a_person_sent_back_to_review_stays(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        _charge(client, migrated_engine, schedule, 0, OLD)
        assert _run(client)["auto_matched"] == 1
        (confirmed,) = _matches(migrated_engine, _first(schedule))
        resp = client.post(f"/matching/{confirmed['id']}/review")
        assert resp.status_code == 200, resp.text
        reopened = client.get(f"/schedules/{schedule['id']}").json()["instances"][0]
        (returned,) = _matches(
            migrated_engine, live_revision_id(reopened["transaction_id"], role="occurrence")
        )
        assert (returned["state"], returned["review_reason"]) == ("proposed", "returned")

        _patch(
            client, schedule, payee_match="equals", payee_match_texts=[{"text": "Another Vendor"}]
        )
        (kept,) = _matches(
            migrated_engine, live_revision_id(reopened["transaction_id"], role="occurrence")
        )
        assert (kept["id"], kept["state"]) == (returned["id"], "proposed")


# --------------------------------------------------------------------------
# Agents (MCP)
# --------------------------------------------------------------------------


def test_an_agent_sets_reads_and_clears_the_rule(
    seeded: None, client: TestClient, live_server: LiveServer
) -> None:
    operator = client.post("/tokens", json={"name": "operator", "scopes": ["read", "write"]})
    assert operator.status_code == 201, operator.text
    token = operator.json()["token"]
    (created,) = _mcp_call(
        live_server.url,
        token,
        [
            (
                "create_schedule",
                {
                    "account": CHECKING,
                    "rrule": "FREQ=MONTHLY",
                    "amount": OLD,
                    "category": "expenses.streaming",
                    "payee": PAYEE,
                    "payee_match": "contains",
                    "payee_match_texts": [{"text": "xstrm media"}],
                },
            )
        ],
    )
    assert "error" not in created, created
    listed, refused, updated, relisted = _mcp_call(
        live_server.url,
        token,
        [
            ("list_schedules", {}),
            (
                "update_schedule",
                {
                    "schedule_id": created["id"],
                    "payee_match": "equals",
                    "payee_match_texts": [{"text": "--"}],
                },
            ),
            ("update_schedule", {"schedule_id": created["id"], "payee_match": "automatic"}),
            ("list_schedules", {}),
        ],
    )
    (row,) = listed["result"] if isinstance(listed, dict) else listed
    assert (row["payee_match"], row["payee_match_texts"]) == (
        "contains",
        [{"text": "xstrm media", "anywhere": False}],
    )
    assert "letters or digits" in refused["error"]
    assert updated["payee_match"] == "automatic"
    (row,) = relisted["result"] if isinstance(relisted, dict) else relisted
    assert "payee_match" not in row and "payee_match_texts" not in row
