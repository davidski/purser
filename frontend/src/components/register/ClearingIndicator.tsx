import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Check } from "lucide-react";
import { useState } from "react";
import type { components } from "../../api/schema";
import { invalidateBalanceChart } from "../../lib/accountChart";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { Hint } from "../Tooltip";

type TransactionOut = components["schemas"]["TransactionOut"];

/** The row's clearing mark (decision 246). A person can mark a row the bank's
 * balance has cleared, and take that mark away (#1455, #1612, decisions 392
 * and 457): the empty ring and a marked check are buttons, on a manual
 * transaction, a transfer's side or a split line that waits for its bank row
 * too; the bank's own check and half ring are not. On an account with no bank
 * feed the person's mark is the only one (#1665, decision 461). */
export function ClearingIndicator({ t, accountId, noFeed = false }: {
  t: TransactionOut;
  accountId?: string;
  /** The account the row is seen from has no bank feed: nothing syncs it. */
  noFeed?: boolean;
}) {
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const toggle = useMutation({
    mutationFn: async (cleared: boolean) => {
      const { error: err } = await api.PUT("/transactions/{tx_id}/cleared", {
        params: { path: { tx_id: t.id } },
        body: { cleared, ...(accountId ? { account: accountId } : {}) },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setError(null);
      qc.invalidateQueries({ queryKey: ["transactions"] });
      qc.invalidateQueries({ queryKey: ["register"] });
      qc.invalidateQueries({ queryKey: ["accounts"] });
      qc.invalidateQueries({ queryKey: ["account"] });
      invalidateBalanceChart(qc);
    },
    onError: (e) => setError(e.message),
  });
  const status = t.clearing_status;
  if (!status || !t.clearing_date) return null;
  const day = formatDate(t.clearing_date).split(",")[0];
  const marked = status === "cleared" && !!t.clearing_marked;
  const markable = status === "not_cleared";
  const unseen = noFeed ? "" : ", the online sync has not seen it yet";
  const text = marked
    ? // The mark ends no wait: a manual transaction still wants its bank row.
      `Cleared: marked cleared on ${day}${t.unmatched ? unseen : ""}`
    : {
        // Without a feed now: one the account had once cleared it.
        cleared: noFeed ? `Cleared: posted on ${day}` : `Cleared: the bank posted it on ${day}`,
        pending: `Pending at the bank since ${day}: seen, not posted yet`,
        not_cleared: `Not cleared: in Purser since ${day}${unseen}`,
      }[status];
  const mark =
    status === "cleared" ? (
      <Check aria-hidden size={16} className="text-success" />
    ) : status === "pending" ? (
      <span aria-hidden className="h-3.5 w-3.5 overflow-hidden rounded-full border border-warning">
        <span className="block h-full w-1/2 bg-warning" />
      </span>
    ) : (
      <span aria-hidden className="h-3.5 w-3.5 rounded-full border border-muted-foreground" />
    );
  const box = "inline-flex h-5 w-5 items-center justify-center rounded-sm";
  if (!marked && !markable) {
    return (
      <Hint focusable announced text={text}>
        <span className={box} role="img" aria-label={text}>
          {mark}
        </span>
      </Hint>
    );
  }
  const label = `${text}. ${marked ? "Mark it not cleared" : "Mark it cleared"}`;
  return (
    <span className="flex flex-col">
      <Hint announced text={label}>
        <button
          type="button"
          className={`${box} hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50`}
          aria-label={label}
          aria-pressed={marked}
          disabled={toggle.isPending}
          onClick={() => toggle.mutate(!marked)}
        >
          {mark}
        </button>
      </Hint>
      {error && (
        <span role="alert" className="mt-1 w-40 text-xs text-destructive">
          {error}
        </span>
      )}
    </span>
  );
}
