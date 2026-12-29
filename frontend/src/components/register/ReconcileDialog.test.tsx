import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import { liveBridge } from "../../lib/live";
import { FakeLive } from "../../test/live";
import { apiMock, fail, mockApi, ok, type CallInit } from "../../test/api";
import { accountOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { ReconcileDialog } from "./ReconcileDialog";

const LIST = "GET /accounts/{account_id}/not-cleared";
const RECONCILE = "POST /accounts/{account_id}/reconcile";

let restore: () => void;

beforeEach(() => {
  // jsdom has the dialog element, with no top-layer methods.
  const prototype = HTMLDialogElement.prototype;
  Object.defineProperties(prototype, {
    showModal: { configurable: true, value(this: HTMLDialogElement) { this.open = true; } },
    close: { configurable: true, value(this: HTMLDialogElement) { this.open = false; } },
  });
  restore = () => {
    Reflect.deleteProperty(prototype, "showModal");
    Reflect.deleteProperty(prototype, "close");
  };
});

afterEach(() => {
  cleanup();
  restore();
});

const item = (over: Record<string, unknown>) => ({
  transaction_id: "tx", date: "2026-11-16", amount: "-1.0000", kind: "transaction", kind_label: "Transaction",
  payee: null, transfer_account: null, memo: null, description: null, ...over,
});
const FUEL = item({ transaction_id: "fuel", amount: "-77.5000", kind: "pending_at_bank", kind_label: "Pending at the bank", payee: "Fuel Stop" });
const MOVE = item({ transaction_id: "move", date: "2026-11-15", amount: "-500.0000", kind: "transfer", kind_label: "Transfer", transfer_account: "Joint Savings" });
const PLUMBER = item({ transaction_id: "plumber", date: "2025-12-22", amount: "-180.0000", kind: "manual_transaction", kind_label: "Manual transaction", payee: "Oak Street Plumbing", memo: "Check 1042" });

const ONLINE = { balance: "1900.0000", statement_balance: "1900.0000", balance_date: "2026-11-16", includes_pending: false };

const notCleared = (over: Record<string, unknown> = {}) => ({
  account_id: "a-1", currency: "USD", as_of: "2026-11-16", cleared_balance: "2400.0000",
  online_balance: ONLINE, items: [FUEL, MOVE, PLUMBER], ...over,
});

type Body = { as_of: string; statement_balance: string; included_ids: string[]; dry_run: boolean };

/** What the server answers for each choice: total, balance, difference from
 * 1900.00. The figures are fixtures; nothing here adds money up. */
const ANSWERS: Record<string, [string, string, string]> = {
  "": ["0.0000", "2400.0000", "-500.0000"],
  fuel: ["-77.5000", "2322.5000", "-422.5000"],
  move: ["-500.0000", "1900.0000", "0.0000"],
  "fuel,move": ["-577.5000", "1822.5000", "77.5000"],
};
const answer = (body: Body, over: Record<string, unknown> = {}) => {
  const [total, balance, difference] = ANSWERS[[...body.included_ids].sort().join()];
  return {
    account_id: "a-1", as_of: body.as_of, statement_balance: body.statement_balance, target_balance: "1900.0000",
    ledger_balance: balance, adjustment: difference, cleared_balance: "2400.0000", included_total: total,
    included_count: body.included_ids.length, dry_run: body.dry_run, ...over,
  };
};

const sent = (path = "/accounts/{account_id}/reconcile") =>
  apiMock.POST.mock.calls.filter(([p]) => p === path).map(([, init]) => (init as CallInit).body as Body);
const reads = () =>
  apiMock.GET.mock.calls.filter(([p]) => p === "/accounts/{account_id}/not-cleared")
    .map(([, init]) => (init as CallInit).params?.query);

function open(over: Parameters<typeof accountOut>[0] = {}) {
  const handlers = { onClose: vi.fn(), onDone: vi.fn() };
  const view = renderWithProviders(<ReconcileDialog account={accountOut({ name: "Everyday Checking", feed_provider: "simplefin", ...over })} {...handlers} />);
  return { ...view, ...handlers, dialog: within(screen.getByRole("dialog")) };
}

const tick = (name: RegExp) => screen.findByRole("checkbox", { name });
const button = (name: string | RegExp) => screen.getByRole("button", { name });

describe("Reconcile dialog (#1612)", () => {
  it("opens on the online balance with one read, nothing ticked, and the server's figures", async () => {
    mockApi({ [LIST]: ok(notCleared()), [RECONCILE]: (init) => ok(answer(init.body as Body)) });
    const { dialog } = open();
    expect(screen.getByRole("dialog", { name: "Reconcile Everyday Checking" })).toBeInTheDocument();
    expect(await dialog.findByRole("radio", { name: "Online balance $1,900.00 as of Nov 16" })).toBeChecked();
    expect(await dialog.findByText("Difference -$500.00")).toBeInTheDocument();
    for (const box of dialog.getAllByRole("checkbox")) expect(box).not.toBeChecked();
    expect(dialog.getByRole("region", { name: "Difference" })).toHaveTextContent(
      "Cleared in Purser, with what you ticked$2,400.00Cleared$2,400.00Ticked · 0$0.00",
    );
    expect(dialog.getByText("3 dated on or before Nov 16")).toBeInTheDocument();
    const rows = dialog.getAllByRole("row").slice(1).map((row) =>
      within(row).getAllByRole("cell").slice(1).map((cell) => cell.textContent));
    expect(rows).toEqual([
      ["Nov 16", "Fuel Stop", "Pending at the bank", "-$77.50"],
      ["Nov 15", "Transfer to Joint Savings", "Transfer", "-$500.00"],
      ["Dec 22, 2025", "Oak Street PlumbingCheck 1042", "Manual transaction", "-$180.00"],
    ]);
    expect(reads()).toEqual([{}]);
    expect(sent()).toEqual([{ as_of: "2026-11-16", statement_balance: "1900.0000", included_ids: [], dry_run: true }]);
    expect(button("Done")).toBeDisabled();
  });

  it("starts the pendings ticked when the online balance includes them, and not for a statement", async () => {
    mockApi({
      [LIST]: ok(notCleared({ online_balance: { ...ONLINE, includes_pending: true } })),
      [RECONCILE]: (init) => ok(answer(init.body as Body)),
    });
    const { user, dialog } = open();
    expect(await tick(/Fuel Stop/)).toBeChecked();
    expect(await tick(/Joint Savings/)).not.toBeChecked();
    expect(await tick(/Oak Street/)).not.toBeChecked();
    expect(await dialog.findByText("Ticked · 1")).toBeInTheDocument();
    await user.click(dialog.getByRole("radio", { name: "A statement" }));
    await waitFor(async () => expect(await tick(/Fuel Stop/)).not.toBeChecked());
  });

  it("ticks to zero, then Done makes the same call for real and says to what", async () => {
    mockApi({ [LIST]: ok(notCleared()), [RECONCILE]: (init) => ok(answer(init.body as Body)) });
    const { user, dialog, onDone, queryClient } = open();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    await user.click(await tick(/Transfer to Joint Savings, Nov 15, -\$500\.00/));
    expect(await dialog.findByText("Same")).toBeInTheDocument();
    expect(dialog.queryByRole("button", { name: /as an adjustment/ })).toBeNull();
    await waitFor(() => expect(button("Done")).toBeEnabled());
    expect(sent().every((body) => body.dry_run)).toBe(true);
    await user.click(button("Done"));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith("Reconciled to $1,900.00 as of Nov 16, 2026."));
    expect(sent().at(-1)).toEqual({
      as_of: "2026-11-16", statement_balance: "1900.0000", included_ids: ["move"], dry_run: false,
    });
    // The account page is read again.
    expect(invalidate).toHaveBeenCalled();
  });

  it("records what is left as an adjustment", async () => {
    mockApi({ [LIST]: ok(notCleared()), [RECONCILE]: (init) => ok(answer(init.body as Body)) });
    const { user, dialog, onDone } = open();
    await user.click(await tick(/Fuel Stop/));
    await user.click(await tick(/Joint Savings/));
    const record = await dialog.findByRole("button", { name: "Record $77.50 as an adjustment" });
    await waitFor(() => expect(record).toBeEnabled());
    expect(button("Done")).toBeDisabled();
    await user.click(record);
    await waitFor(() => expect(onDone).toHaveBeenCalledWith(
      "Reconciled to $1,900.00 as of Nov 16, 2026. Adjustment recorded: $77.50.",
    ));
    expect(sent().at(-1)).toMatchObject({ included_ids: ["fuel", "move"], dry_run: false });
  });

  it("keeps the last figures and holds the buttons while an answer is on its way", async () => {
    let release = () => {};
    mockApi({
      [LIST]: ok(notCleared()),
      [RECONCILE]: (init) => {
        const body = init.body as Body;
        if (body.included_ids.length < 2) return ok(answer(body));
        return new Promise((resolve) => { release = () => resolve(ok(answer(body))); });
      },
    });
    const { user, dialog } = open();
    await user.click(await tick(/Joint Savings/));
    await waitFor(() => expect(button("Done")).toBeEnabled());
    await user.click(await tick(/Fuel Stop/));
    // At once, before the next question is even sent.
    expect(button("Done")).toBeDisabled();
    await waitFor(() => expect(sent().at(-1)?.included_ids).toEqual(["fuel", "move"]));
    expect(dialog.getByText("Same")).toBeInTheDocument();
    expect(button("Done")).toBeDisabled();
    release();
    expect(await dialog.findByText("Difference $77.50")).toBeInTheDocument();
    expect(button("Done")).toBeDisabled();
  });

  it("reconciles to a statement: its date reads the list again and keeps the ticks still listed", async () => {
    mockApi({
      [LIST]: (init) => ok(init.params?.query?.as_of === "2026-11-15"
        ? notCleared({ as_of: "2026-11-15", items: [MOVE, PLUMBER] })
        : notCleared()),
      [RECONCILE]: (init) => ok(answer(init.body as Body)),
    });
    const { user, dialog } = open();
    await user.click(await tick(/Fuel Stop/));
    await user.click(await tick(/Joint Savings/));
    await user.click(dialog.getByRole("radio", { name: "A statement" }));
    // The statement starts on the list's date, with no figure to compare.
    expect(dialog.getByLabelText("Ending date")).toHaveValue("2026-11-16");
    expect(dialog.queryByText(/^Difference/)).toBeNull();
    expect(dialog.queryByRole("button", { name: /as an adjustment/ })).toBeNull();
    await user.type(dialog.getByLabelText("Ending balance"), "$1,900.00");
    const date = dialog.getByLabelText("Ending date");
    await user.clear(date);
    await user.type(date, "2026-11-15");
    await waitFor(() => expect(dialog.queryByRole("checkbox", { name: /Fuel Stop/ })).toBeNull());
    expect(await tick(/Joint Savings/)).toBeChecked();
    expect(await dialog.findByText("Same")).toBeInTheDocument();
    expect(dialog.getByRole("region", { name: "Difference" })).toHaveTextContent("Statement balance$1,900.00ending Nov 15");
    await waitFor(() => expect(button("Done")).toBeEnabled());
    expect(sent().at(-1)).toEqual({
      as_of: "2026-11-15", statement_balance: "1900.00", included_ids: ["move"], dry_run: true,
    });
  });

  it("offers no choice when there is no online balance, and holds the buttons without an amount", async () => {
    mockApi({
      [LIST]: ok(notCleared({ online_balance: null, as_of: "2026-11-17" })),
      [RECONCILE]: (init) => ok(answer(init.body as Body)),
    });
    const { user, dialog } = open();
    expect(await dialog.findByLabelText("Ending date")).toHaveValue("2026-11-17");
    expect(dialog.queryByRole("radio")).toBeNull();
    expect(dialog.queryByText("Online balance")).toBeNull();
    const balance = dialog.getByLabelText("Ending balance");
    await user.type(balance, "19x");
    expect(balance).toBeInvalid();
    await user.click(await tick(/Joint Savings/));
    // What is cleared and ticked shows; there is nothing to compare it with.
    expect(await dialog.findByText("Ticked · 1")).toBeInTheDocument();
    expect(dialog.queryByText("Same")).toBeNull();
    expect(button("Done")).toBeDisabled();
    await user.clear(balance);
    await user.type(balance, "1900");
    await waitFor(() => expect(button("Done")).toBeEnabled());
  });

  it("shows a card's figures as its page does, and sends the balance as the statement prints it", async () => {
    mockApi({
      [LIST]: ok(notCleared({
        cleared_balance: "-300.0000", items: [],
        online_balance: { ...ONLINE, balance: "-425.0000", statement_balance: "425.0000" },
      })),
      [RECONCILE]: (init) => ok(answer(init.body as Body, {
        target_balance: "-425.0000", ledger_balance: "-300.0000", cleared_balance: "-300.0000", adjustment: "-125.0000",
      })),
    });
    const { user, dialog } = open({ type: "credit_card" });
    expect(await dialog.findByRole("radio", { name: "Online balance -$425.00 as of Nov 16" })).toBeChecked();
    expect(await dialog.findByText("Difference -$125.00")).toBeInTheDocument();
    expect(sent()[0].statement_balance).toBe("425.0000");
    expect(dialog.getByText("No transactions to clear on or before Nov 16.")).toBeInTheDocument();
    expect(dialog.queryByRole("table")).toBeNull();
    await user.click(dialog.getByRole("radio", { name: "A statement" }));
    await user.type(dialog.getByLabelText("Ending balance"), "425.00");
    await waitFor(() => expect(sent().at(-1)?.statement_balance).toBe("425.00"));
  });

  it.each([
    ["no longer lists", "assets.checking does not list these as not cleared on or before 2026-11-16: move"],
    ["can never clear", "transaction move: the side on assets.checking has no clearing mark to change"],
  ])("reads the list again when it names a transaction the server %s", async (_what, refusal) => {
    let cleared = false;
    mockApi({
      [LIST]: () => ok(notCleared(cleared ? { items: [FUEL, PLUMBER] } : {})),
      [RECONCILE]: (init) => {
        const body = init.body as Body;
        if (!body.included_ids.includes("move")) return ok(answer(body));
        cleared = true;
        return fail(422, refusal);
      },
    });
    const { user, dialog } = open();
    await user.click(await tick(/Joint Savings/));
    await waitFor(() => expect(dialog.queryByRole("checkbox", { name: /Joint Savings/ })).toBeNull());
    expect(await dialog.findByText("Ticked · 0")).toBeInTheDocument();
    await waitFor(() => expect(dialog.queryByRole("alert")).toBeNull());
    expect(reads()).toHaveLength(2);
  });

  it("says so when Done is refused because the list changed, and stays open", async () => {
    let cleared = false;
    mockApi({
      [LIST]: () => ok(notCleared(cleared ? { items: [FUEL, PLUMBER] } : {})),
      [RECONCILE]: (init) => {
        const body = init.body as Body;
        if (body.dry_run) return ok(answer(body));
        cleared = true;
        return fail(422, "assets.checking does not list these as not cleared on or before 2026-11-16: move");
      },
    });
    const { user, dialog, onDone } = open();
    await user.click(await tick(/Joint Savings/));
    await waitFor(() => expect(button("Done")).toBeEnabled());
    await user.click(button("Done"));
    expect(await dialog.findByRole("alert")).toHaveTextContent("The list has changed. Check the figures again.");
    await waitFor(() => expect(dialog.queryByRole("checkbox", { name: /Joint Savings/ })).toBeNull());
    expect(await dialog.findByText("Difference -$500.00")).toBeInTheDocument();
    expect(onDone).not.toHaveBeenCalled();
    await user.click(await tick(/Fuel Stop/));
    expect(dialog.queryByRole("alert")).toBeNull();
  });

  it("keeps the fields and the list when the ending date is refused, so it can be corrected", async () => {
    mockApi({
      [LIST]: (init) => init.params?.query?.as_of === "2026-11-30"
        ? fail(422, "as_of 2026-11-30 is in the future") : ok(notCleared()),
      [RECONCILE]: (init) => ok(answer(init.body as Body)),
    });
    const { user, dialog } = open();
    await user.click(await tick(/Joint Savings/));
    await user.click(dialog.getByRole("radio", { name: "A statement" }));
    await user.type(dialog.getByLabelText("Ending balance"), "1900");
    await waitFor(() => expect(button("Done")).toBeEnabled());
    const date = dialog.getByLabelText("Ending date");
    await user.clear(date);
    await user.type(date, "2026-11-30");
    expect(await dialog.findByRole("alert")).toHaveTextContent("The ending date is in the future.");
    expect(button("Done")).toBeDisabled();
    expect(dialog.queryByText("Same")).toBeNull();
    expect(await tick(/Joint Savings/)).toBeChecked();
    await user.clear(date);
    await user.type(date, "2026-11-16");
    await waitFor(() => expect(button("Done")).toBeEnabled());
    expect(dialog.queryByRole("alert")).toBeNull();
    expect(sent().every((body) => body.as_of === "2026-11-16")).toBe(true);
  });

  it("shows the server's reason for any other refusal, and asks again on request", async () => {
    let refused = true;
    mockApi({
      [LIST]: ok(notCleared()),
      [RECONCILE]: (init) => refused ? fail(422, "assets.checking is closed") : ok(answer(init.body as Body)),
    });
    const { user, dialog } = open();
    expect(await dialog.findByRole("alert")).toHaveTextContent("assets.checking is closed");
    expect(button("Done")).toBeDisabled();
    refused = false;
    await user.click(button("Try again"));
    expect(await dialog.findByText("Difference -$500.00")).toBeInTheDocument();
  });

  it("reads the figures again when a sync changes the ledger while it is open", async () => {
    const live = new FakeLive();
    live.install();
    let difference = "-500.0000";
    mockApi({
      [LIST]: ok(notCleared()),
      [RECONCILE]: (init) => ok(answer(init.body as Body, { adjustment: difference })),
    });
    const view = open();
    liveBridge.start(view.queryClient, {});
    live.open();
    expect(await view.dialog.findByText("Difference -$500.00")).toBeInTheDocument();
    await view.user.click(await tick(/Fuel Stop/));
    await waitFor(() => expect(button(/as an adjustment/)).toBeEnabled());
    difference = "-12.0000";
    live.changed({ entities: [{ type: "transaction", id: "t-1" }] });
    expect(await view.dialog.findByText("Difference -$12.00")).toBeInTheDocument();
  });

  it("writes nothing on Cancel or Escape", async () => {
    mockApi({ [LIST]: ok(notCleared()), [RECONCILE]: (init) => ok(answer(init.body as Body)) });
    const { user, onClose } = open();
    await user.click(await tick(/Joint Savings/));
    await waitFor(() => expect(button("Done")).toBeEnabled());
    await user.click(button("Cancel"));
    expect(onClose).toHaveBeenCalledTimes(1);
    // The browser turns Escape into the dialog's cancel event.
    screen.getByRole("dialog").dispatchEvent(new Event("cancel", { cancelable: true }));
    expect(onClose).toHaveBeenCalledTimes(2);
    expect(sent().every((body) => body.dry_run)).toBe(true);
  });
});

describe("Reconcile dialog, ticking the whole list (#1665)", () => {
  const box = (name: string) => screen.findByRole<HTMLInputElement>("checkbox", { name });
  const ticked = () => screen.getAllByRole<HTMLInputElement>("checkbox", { name: /^The figure includes/ }).map((b) => b.checked);
  const any = (init: CallInit) => {
    const body = init.body as Body;
    return ok({
      as_of: body.as_of, target_balance: "0.0000", ledger_balance: "0.0000", adjustment: "0.0000", cleared_balance: "0.0000",
      included_total: "0.0000", included_count: body.included_ids.length,
    });
  };

  it("ticks and clears everything from the header, with one call each, and shows a mix", async () => {
    mockApi({ [LIST]: ok(notCleared()), [RECONCILE]: any });
    const { user, dialog } = open();
    const all = await box("All");
    expect(all).not.toBeChecked();
    expect(all.indeterminate).toBe(false);
    await user.click(await tick(/Fuel Stop/));
    expect(all.indeterminate).toBe(true);
    await dialog.findByText("Ticked · 1");
    const before = sent().length;
    await user.click(all);
    expect(ticked()).toEqual([true, true, true]);
    expect(all).toBeChecked();
    expect(all.indeterminate).toBe(false);
    await dialog.findByText("Ticked · 3");
    expect(sent()).toHaveLength(before + 1);
    await user.click(all);
    expect(ticked()).toEqual([false, false, false]);
    await dialog.findByText("Ticked · 0");
    expect(sent().at(-1)?.included_ids).toEqual([]);
  });

  it("asks for one answer at a time, and once more for what changed meanwhile", async () => {
    const answers: (() => void)[] = [];
    mockApi({
      [LIST]: ok(notCleared()),
      [RECONCILE]: (init) => new Promise((resolve) => { answers.push(() => resolve(any(init))); }),
    });
    const { user, dialog } = open();
    const pause = () => new Promise((resolve) => setTimeout(resolve, 300));
    await waitFor(() => expect(answers).toHaveLength(1));
    // Two changes, each past the pause, while the first answer is on its way.
    await user.click(await tick(/Fuel Stop/));
    await pause();
    await user.click(await tick(/Joint Savings/));
    await pause();
    expect(answers).toHaveLength(1);
    answers[0]();
    await waitFor(() => expect(answers).toHaveLength(2));
    expect(sent()[1].included_ids).toEqual(["fuel", "move"]);
    // The first answer's figures, and no button acts on them.
    expect(dialog.getByText("Ticked · 0")).toBeInTheDocument();
    expect(button("Done")).toBeDisabled();
    answers[1]();
    await dialog.findByText("Ticked · 2");
    await waitFor(() => expect(button("Done")).toBeEnabled());
    await pause();
    expect(answers).toHaveLength(2);
  });

  const byHand = { feed_provider: null, type: "cash" };
  const lists = {
    [LIST]: (init: CallInit) => ok(notCleared({
      online_balance: null,
      ...(init.params?.query?.as_of === "2026-11-15" ? { as_of: "2026-11-15", items: [MOVE, PLUMBER] } : {}),
    })),
    [RECONCILE]: any,
  };

  it("starts everything ticked the first time on an account with no bank feed, after a new date too", async () => {
    mockApi(lists);
    const { user, dialog } = open({ ...byHand, last_reconciled_on: null });
    expect(await box("All")).toBeChecked();
    expect(ticked()).toEqual([true, true, true]);
    await dialog.findByText("Ticked · 3");
    await user.click(await tick(/Oak Street/));
    const date = dialog.getByLabelText("Ending date");
    await user.clear(date);
    await user.type(date, "2026-11-15");
    // What was unticked stays so; the rest of the new list is ticked.
    await waitFor(() => expect(ticked()).toEqual([true, false]));
    expect((await box("All")).indeterminate).toBe(true);
  });

  it("starts nothing ticked once it has been reconciled", async () => {
    mockApi(lists);
    open({ ...byHand, last_reconciled_on: "2026-10-31" });
    expect(await box("All")).not.toBeChecked();
    expect(ticked()).toEqual([false, false, false]);
  });

  it("starts nothing ticked on an account with a feed that was never reconciled", async () => {
    mockApi(lists);
    open({ last_reconciled_on: null });
    await box("All");
    expect(ticked()).toEqual([false, false, false]);
  });
});
