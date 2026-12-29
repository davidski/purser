import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { ClearingIndicator } from "./ClearingIndicator";

type TransactionOut = components["schemas"]["TransactionOut"];

const row = (over: Partial<TransactionOut>): TransactionOut =>
  ({
    id: "tx-1",
    date: "2026-11-12",
    status: "posted",
    clearing_status: "not_cleared",
    clearing_date: "2026-11-12",
    clearing_marked: false,
    ...over,
  }) as TransactionOut;

const PUT = "PUT /transactions/{tx_id}/cleared";

describe("ClearingIndicator (#1455)", () => {
  it("marks a posted row the bank has not sent cleared, on the register's account", async () => {
    mockApi({ [PUT]: ok({}) });
    renderWithProviders(<ClearingIndicator t={row({})} accountId="acct-1" />);
    await userEvent.click(screen.getByRole("button", { name: /^Not cleared:.*Mark it cleared$/ }));
    expect(apiMock.PUT).toHaveBeenCalledWith("/transactions/{tx_id}/cleared", {
      params: { path: { tx_id: "tx-1" } },
      body: { cleared: true, account: "acct-1" },
    });
  });

  it.each([
    ["a waiting manual transaction", { status: "pending" as const, unmatched: "hand_entry" as const }],
    ["a waiting transfer side", { unmatched: "transfer_side" as const }],
    ["a scheduled transaction", { status: "expected" as const }],
  ])("marks %s cleared too (#1612)", async (_name, over) => {
    mockApi({ [PUT]: ok({}) });
    renderWithProviders(<ClearingIndicator t={row(over)} accountId="acct-1" />);
    await userEvent.click(screen.getByRole("button", { name: /Mark it cleared$/ }));
    expect(apiMock.PUT).toHaveBeenCalledWith("/transactions/{tx_id}/cleared", {
      params: { path: { tx_id: "tx-1" } },
      body: { cleared: true, account: "acct-1" },
    });
  });

  it("takes a person's mark away, from a list across accounts", async () => {
    mockApi({ [PUT]: ok({}) });
    renderWithProviders(<ClearingIndicator t={row({ clearing_status: "cleared", clearing_marked: true })} />);
    const button = screen.getByRole("button", { name: /^Cleared: marked cleared on .*Mark it not cleared$/ });
    expect(button).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(button);
    expect(apiMock.PUT).toHaveBeenCalledWith("/transactions/{tx_id}/cleared", {
      params: { path: { tx_id: "tx-1" } },
      body: { cleared: false },
    });
  });

  it("says a marked manual transaction still waits for the bank (#1612)", () => {
    renderWithProviders(
      <ClearingIndicator t={row({ status: "pending", clearing_status: "cleared", clearing_marked: true, unmatched: "hand_entry" })} />,
    );
    expect(screen.getByRole("button", {
      name: "Cleared: marked cleared on Nov 12, the online sync has not seen it yet. Mark it not cleared",
    })).toHaveAttribute("aria-pressed", "true");
  });

  it.each([
    ["not cleared", {}, "Not cleared: in Purser since Nov 12. Mark it cleared"],
    ["marked", { clearing_status: "cleared" as const, clearing_marked: true }, "Cleared: marked cleared on Nov 12. Mark it not cleared"],
  ])("names no sync on an account with no bank feed: %s (#1665)", async (_name, over, words) => {
    mockApi({ [PUT]: ok({}) });
    renderWithProviders(<ClearingIndicator t={row({ status: "pending", ...over })} accountId="acct-1" noFeed />);
    await userEvent.click(screen.getByRole("button", { name: words }));
    expect(apiMock.PUT).toHaveBeenCalledTimes(1);
  });

  it("names no bank on a row a former feed cleared (#1665)", () => {
    renderWithProviders(<ClearingIndicator t={row({ clearing_status: "cleared" })} noFeed />);
    expect(screen.getByRole("img", { name: "Cleared: posted on Nov 12" })).toBeInTheDocument();
  });

  it.each([
    ["the bank's check", { clearing_status: "cleared" as const }],
    ["a bank pending", { clearing_status: "pending" as const }],
  ])("is no button for %s", (_name, over) => {
    renderWithProviders(<ClearingIndicator t={row(over)} />);
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(screen.getByRole("img")).toBeInTheDocument();
  });

  it("shows the server's reason when the mark is refused", async () => {
    mockApi({ [PUT]: fail(422, "this side has no clearing mark to change") });
    renderWithProviders(<ClearingIndicator t={row({})} />);
    await userEvent.click(screen.getByRole("button"));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("no clearing mark"));
  });
});
