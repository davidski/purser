"""Usability journeys for reconciling an account, in a real browser (#1612, #1665).

``run_setup_drill.py`` runs them on every release, last. They start on Overview
and use only what is on screen, never a typed route.

  J13  a person enters a manual transaction the bank has not sent, opens
       Reconcile from the account's options, ticks that transaction as one the
       statement includes, sees that the figures are the same, and finds the
       transaction marked cleared
  J14  a person keeps a cash account with no bank feed: they enter three
       transactions, and the first Reconcile has all of them ticked; they
       untick one the count does not show; the register marks the other two and
       counts one as not cleared, and the next Reconcile starts with that one
       not ticked

J13 leaves the one transaction it added, cleared, and posts no adjustment. It
needs a checking or savings account with a bank feed, so a Purser without one
runs J14 alone (``feed=False``). J14 adds its own cash account over the API (the
web app has no form for one) and leaves it with its three transactions. On
their own:

  uv run --group e2e python tests/e2e/reconcile_journeys.py \\
      http://localhost:8000 admin@example.com ADMIN-PASSWORD
"""

from __future__ import annotations

import re
import sys
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

# (id, what, ok, detail): Report.add in run_setup_drill.py.
Add = Callable[[str, str, bool, str], object]
WAIT_MS = 20000
PAYEE = "Zinnia Example Hardware"
SHOPS = ("Zinnia Example Bakery", "Zinnia Example Books", "Zinnia Example Market")


def run(
    browser: Any,
    base: str,
    admin_email: str,
    admin_password: str,
    add: Add,
    *,
    feed: bool = True,
) -> bool:
    """Run the journeys (J13 only with a ``feed``) and ``add`` a check for
    each. Stops at the first that fails; False then."""
    from playwright.sync_api import expect

    page = browser.new_context().new_page()
    page.set_default_timeout(WAIT_MS)
    options = page.get_by_role("button", name="Account options")
    dialog = page.get_by_role("dialog", name=re.compile("^Reconcile "))
    figures = dialog.get_by_role("region", name="Difference")

    def open_a_synced_account() -> None:
        sidebar = page.get_by_role("navigation", name="Main")
        accounts = sidebar.get_by_role("list", name="Banking", exact=True).get_by_role("link")
        accounts.first.wait_for()
        for index in range(accounts.count()):
            accounts.nth(index).click()
            expect(accounts.nth(index)).to_have_attribute("aria-current", "page")
            options.wait_for()
            if page.get_by_text("Synced through", exact=True).count():
                return
        raise AssertionError("no account under Banking has a bank feed")

    def sign_in() -> None:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()

    def add_transaction(payee: str, amount: str) -> None:
        page.get_by_role("button", name="Add transaction").click()
        form = page.get_by_role("form", name="Add transaction")
        form.get_by_role("combobox", name="Payee (optional)").fill(payee)
        expenses = form.get_by_label("Category or account").locator('option[value^="expenses."]')
        expenses.first.wait_for(state="attached")
        form.get_by_label("Category or account").select_option(
            value=expenses.first.get_attribute("value")
        )
        form.get_by_label("Amount").fill(amount)
        form.get_by_role("button", name="Save").click()
        page.get_by_role("status").filter(has_text="Saved.").wait_for()

    def open_reconcile() -> None:
        options.click()
        page.get_by_role("menuitem", name="Reconcile…").click()

    def shown_balance() -> str:
        """What is cleared, with what is ticked, as the dialog shows it."""
        shown = re.search(r"what you ticked\s*(-?\$[\d,]+\.\d\d)", figures.inner_text())
        assert shown, f"no figure for what is cleared: {figures.inner_text()!r}"
        return shown.group(1)

    def reconcile() -> None:
        sign_in()
        open_a_synced_account()
        add_transaction(PAYEE, "4.25")
        open_reconcile()
        day = dialog.get_by_label("Ending date")
        statement = dialog.get_by_role("radio", name="A statement")
        # Without an online balance the statement's fields are there already.
        statement.or_(day).first.wait_for()
        if statement.count():
            statement.check()
        # A statement that ends today, so it can include the new transaction.
        day.fill(day.get_attribute("max"))
        dialog.get_by_role("checkbox", name=re.compile(f"includes {PAYEE}, ")).check()
        expect(figures).to_contain_text("Ticked · 1")
        balance = shown_balance()
        done = dialog.get_by_role("button", name="Done", exact=True)
        expect(done).to_be_disabled()
        dialog.get_by_label("Ending balance").fill(balance)
        expect(figures.get_by_text("Same", exact=True)).to_be_visible()
        expect(done).to_be_enabled()
        done.click()

        expect(dialog).to_have_count(0)
        said = page.get_by_role("status").filter(has_text=f"Reconciled to {balance} as of")
        said.wait_for()
        assert "djustment" not in said.inner_text(), said.inner_text()
        row = page.get_by_role("row").filter(has_text=PAYEE)
        row.first.get_by_role("button", name=re.compile("^Cleared: marked cleared")).wait_for()

    def reconcile_cash() -> None:
        if not feed:
            sign_in()
        tag = uuid.uuid4().hex[:8]
        name = f"Zinnia Cash {tag}"
        status = page.evaluate(
            """(body) => fetch("/accounts", {method: "POST", body: JSON.stringify(body),
                 headers: {"Content-Type": "application/json"}}).then((r) => r.status)""",
            {"name": name, "type": "cash", "path": f"assets.zinnia_{tag}", "currency": "USD"},
        )
        assert status in (200, 201), f"adding the cash account answered {status}"
        page.reload()
        page.get_by_role("navigation", name="Main").get_by_role("link", name=name).click()
        page.get_by_role("heading", level=1, name=name).wait_for()
        for payee, amount in zip(SHOPS, ("4.25", "18.00", "31.40"), strict=True):
            add_transaction(payee, amount)
        tab = page.get_by_role("tab", name=re.compile("^Not cleared"))
        expect(tab).to_contain_text("3")
        ring = page.get_by_role("button", name=re.compile("^Not cleared: in Purser since"))
        expect(ring).to_have_count(3)

        # The first time: everything ticked, and one the count does not show.
        open_reconcile()
        every = dialog.get_by_role("checkbox", name="All", exact=True)
        expect(every).to_be_checked()
        dialog.get_by_role("checkbox", name=re.compile(f"includes {SHOPS[1]}, ")).uncheck()
        expect(figures).to_contain_text("Ticked · 2")
        balance = shown_balance()
        dialog.get_by_label("Ending balance").fill(balance)
        done = dialog.get_by_role("button", name="Done", exact=True)
        expect(done).to_be_enabled()
        done.click()
        expect(dialog).to_have_count(0)
        page.get_by_role("status").filter(has_text=f"Reconciled to {balance} as of").wait_for()
        marked = page.get_by_role("button", name=re.compile("^Cleared: marked cleared"))
        expect(marked).to_have_count(2)
        expect(ring).to_have_count(1)
        expect(tab).to_contain_text("1")
        tab.click()
        page.get_by_text("In Purser and not marked cleared yet.").wait_for()
        expect(page.get_by_role("row").filter(has_text=SHOPS[1])).to_have_count(1)

        # The next time: what was left, not ticked.
        open_reconcile()
        left = dialog.get_by_role("checkbox", name=re.compile("^The figure includes"))
        expect(left).to_have_count(1)
        expect(left).not_to_be_checked()
        expect(every).not_to_be_checked()
        dialog.get_by_role("button", name="Cancel").click()

    fed = (
        "J13",
        "reconciling an account clears the transactions the statement includes",
        reconcile,
    )
    cash = (
        "J14",
        "a cash account's first reconcile starts ticked and leaves what was unticked",
        reconcile_cash,
    )
    for id_, what, journey in (fed, cash) if feed else (cash,):
        try:
            journey()
        except Exception as exc:
            page.screenshot(path=str(Path(tempfile.gettempdir()) / f"purser-journey-{id_}.png"))
            add(id_, what, False, f"{type(exc).__name__}: {str(exc)[:300]} (at {page.url})")
            return False
        add(id_, what, True, "")
    return True


def main() -> int:
    from playwright.sync_api import sync_playwright

    if len(sys.argv) != 4:
        print(__doc__)
        return 2

    def add(id_: str, what: str, ok: bool, detail: str) -> None:
        print(f"[{'PASS' if ok else 'FAIL'}] {id_} {what} {detail}".rstrip(), flush=True)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            return 0 if run(browser, sys.argv[1], sys.argv[2], sys.argv[3], add) else 1
        finally:
            browser.close()


if __name__ == "__main__":
    sys.exit(main())
