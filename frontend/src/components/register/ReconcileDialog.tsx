import { memo, useCallback, useEffect, useId, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check } from "lucide-react";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { useLedgerToday } from "../../lib/clock";
import { formatDate } from "../../lib/dates";
import { liveBridge } from "../../lib/live";
import { formatNonzeroMoney, moneySign } from "../../lib/money";
import { transferLabel } from "../../lib/names";
import { useDebouncedValue } from "../../lib/useDebouncedValue";
import { cn } from "../../lib/utils";
import { DateInput } from "../DateInput";
import { Button, ErrorText, Input } from "../ui";

type AccountOut = components["schemas"]["AccountOut"];
type NotCleared = components["schemas"]["NotClearedOut"];
type Item = components["schemas"]["NotClearedItemOut"];
type Result = components["schemas"]["ReconcileResult"];

/** The accounts "Reconcile…" is for: their balance is the sum of their
 * transactions. A loan or property has Record balance or Record value. */
export const RECONCILE_TYPES: ReadonlySet<string> = new Set(["checking", "savings", "cash", "credit_card"]);

/** The figures are asked for once ticking or typing pauses this long: longer
 * for a long list, where one answer takes the server about a second. */
const figuresPause = (items: number) => (items > 1000 ? 800 : 150);

/** The first part of this dialog's query keys. */
const KEY = "reconcile";

type To = "online" | "statement";
/** What one call asks the server; `given` is false while the statement's
 * balance is not a whole amount yet. */
type Ask = { to: To; as_of: string; statement_balance: string; given: boolean; included_ids: string[] };

const AMOUNT = /^-?\$?(\d{1,3}(,\d{3})+|\d{1,16})(\.\d{1,4})?$/;

/** The amount a person typed as the decimal string the API takes
 * ("$2,600.00" -> "2600.00"), or null when it is not one. */
function typedAmount(text: string): string | null {
  const typed = text.trim();
  return AMOUNT.test(typed) ? typed.replace(/[$,]/g, "") : null;
}

/** "Dec 24", with its year when that is not this year. */
function shortDay(day: string, today: string): string {
  const full = formatDate(day);
  return day.slice(0, 4) === today.slice(0, 4) ? full.split(",")[0] : full;
}

function itemName(item: Item): string {
  if (item.payee) return item.payee;
  if (item.transfer_account)
    return transferLabel(item.transfer_account, moneySign(item.amount) > 0 ? "credit" : "debit");
  return item.description || item.kind_label;
}

/** The server names an id it does not list any more: a sync cleared that
 * transaction since the list was read. */
class ListChanged extends Error {}

async function post(accountId: string, ask: Ask, dryRun: boolean): Promise<Result> {
  const { data, error } = await api.POST("/accounts/{account_id}/reconcile", {
    params: { path: { account_id: accountId } },
    body: {
      as_of: ask.as_of,
      statement_balance: ask.statement_balance,
      included_ids: ask.included_ids,
      dry_run: dryRun,
    } as components["schemas"]["ReconcileRequest"],
  });
  if (error || !data) {
    const message = errorDetail(error);
    if (ask.included_ids.some((id) => message.includes(id)))
      throw new ListChanged("The list has changed. Check the figures again.");
    throw new Error(message);
  }
  return data;
}

/** One transaction of the list. A first reconcile can list thousands (#1665),
 * so a tick draws only the rows it changes. */
const ItemRow = memo(function ItemRow({ item, ticked, today, currency, onTick }: {
  item: Item;
  ticked: boolean;
  today: string;
  currency: string;
  onTick: (id: string, ticked: boolean) => void;
}) {
  const name = itemName(item);
  const day = shortDay(item.date, today);
  const amount = formatNonzeroMoney(item.amount, currency);
  return (
    <tr>
      <td className="p-0">
        <label className="flex h-12 w-11 items-center">
          <input
            type="checkbox"
            className="size-[18px] accent-primary"
            aria-label={`The figure includes ${name}, ${day}, ${amount}`}
            checked={ticked}
            onChange={(e) => onTick(item.transaction_id, e.target.checked)}
          />
        </label>
      </td>
      <td className="whitespace-nowrap py-2 pr-2">{day}</td>
      <td className="py-2 pr-2">
        <span className="[overflow-wrap:anywhere]">{name}</span>
        {item.memo && (
          <span className="block text-xs text-muted-foreground [overflow-wrap:anywhere]">{item.memo}</span>
        )}
      </td>
      <td className="py-2 pr-2 text-[13px] text-muted-foreground">{item.kind_label}</td>
      <td className="whitespace-nowrap py-2 pr-1 text-right font-medium tabular-nums">{amount}</td>
    </tr>
  );
});

/** Reconcile an account (#1612, decision 457): choose the bank's figure, tick
 * the not cleared transactions it includes, and see the difference. Every
 * figure is the server's answer to a dry run of the call that Done and
 * "Record … as an adjustment" then make. */
export function ReconcileDialog({ account, trigger, onClose, onDone }: {
  account: AccountOut;
  /** Where focus returns when the dialog closes. */
  trigger?: HTMLElement | null;
  onClose: () => void;
  /** The account was reconciled; `message` says to what. */
  onDone: (message: string) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const id = useId();
  const qc = useQueryClient();
  const today = useLedgerToday();
  // null until the person chooses: the online balance when there is one.
  const [chosen, setChosen] = useState<To | null>(null);
  // null until a statement is chosen: it starts at the list's own date.
  const [endingDate, setEndingDate] = useState<string | null>(null);
  const [endingBalance, setEndingBalance] = useState("");
  // The ticks the person changed, by transaction; the rest follow the default.
  const [ticks, setTicks] = useState<ReadonlyMap<string, boolean>>(new Map());

  useEffect(() => {
    const panel = dialog.current;
    if (!panel) return;
    panel.showModal();
    // The controls come with the list; until then only Cancel could take it.
    title.current?.focus();
    return () => {
      panel.close();
      if (trigger?.isConnected) trigger.focus();
    };
  }, [trigger]);

  const through = chosen === "statement" && endingDate ? endingDate : null;
  const list = useQuery({
    queryKey: [KEY, "not-cleared", account.id, through],
    queryFn: async (): Promise<NotCleared> => {
      const { data, error } = await api.GET("/accounts/{account_id}/not-cleared", {
        params: { path: { account_id: account.id }, query: through ? { as_of: through } : {} },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
    gcTime: 0,
    // The last list stays while another date's is read.
    placeholderData: (last) => last,
  });

  // The last list that was read: a date the server refuses (one ahead of
  // today) leaves it, and the field to correct, on screen.
  const [shown, setShown] = useState<NotCleared | null>(null);
  if (list.data && list.data !== shown) setShown(list.data);

  const online = shown?.online_balance ?? null;
  const to: To = online ? (chosen ?? "online") : "statement";
  const items = shown?.items ?? [];
  // Without a bank feed the first reconcile is of everything entered so far:
  // all of it starts ticked, and what the statement lacks is unticked (#1665).
  const first = !account.feed_provider && !account.last_reconciled_on;
  const isTicked = (item: Item) =>
    ticks.get(item.transaction_id) ??
    (first || to === "online" && !!online?.includes_pending && item.kind === "pending_at_bank");
  const included = items.filter(isTicked).map((item) => item.transaction_id);
  const date = endingDate ?? shown?.as_of ?? "";
  const typed = typedAmount(endingBalance);

  // Without a statement balance yet, the call still answers what is cleared
  // and ticked; only those figures are shown from it.
  const ask: Ask | null = !shown || (to === "statement" && !date) ? null : {
    to,
    ...(to === "online" && online
      ? { as_of: online.balance_date, statement_balance: online.statement_balance, given: true }
      : { as_of: date, statement_balance: typed ?? "0", given: typed !== null }),
    included_ids: included,
  };
  const asked = JSON.stringify(ask);
  const settled = useDebouncedValue(asked, figuresPause(items.length));
  // What the figures were last asked for. One question at a time: what changes
  // while its answer is on the way is asked once, when that has come. Several
  // at once queue on the server and hold up every other read (#1665).
  const [sent, setSent] = useState(settled);
  const figures = useQuery({
    queryKey: [KEY, "figures", account.id, sent],
    queryFn: async () => {
      // A write (a sync, another window) changes the answer: read it again.
      liveBridge.refreshOnChange();
      const question = JSON.parse(sent) as Ask;
      return { ...(await post(account.id, question, true)), to: question.to, given: question.given };
    },
    enabled: sent !== "null" && !!list.data && !list.isPlaceholderData,
    gcTime: 0,
    // A refusal shows at once, with Try again.
    retry: false,
    // The last figures stay on screen until the next ones.
    placeholderData: (last) => last,
  });

  if (sent !== settled && !figures.isFetching) setSent(settled);

  const rereadList = () => void qc.invalidateQueries({ queryKey: [KEY, "not-cleared", account.id] });
  const figuresError = figures.error;
  useEffect(() => {
    if (figuresError instanceof ListChanged)
      void qc.invalidateQueries({ queryKey: [KEY, "not-cleared", account.id] });
  }, [figuresError, qc, account.id]);

  const amount = (value: string) => formatNonzeroMoney(value, account.currency);
  const save = useMutation({
    mutationFn: () => post(account.id, JSON.parse(sent) as Ask, false),
    onSuccess: (done) => {
      const recorded = moneySign(done.adjustment) === 0 ? "" : ` Adjustment recorded: ${amount(done.adjustment)}.`;
      onDone(`Reconciled to ${amount(done.target_balance)} as of ${formatDate(done.as_of)}.${recorded}`);
      // The balances, the register and the reports can all have changed.
      void qc.invalidateQueries({ predicate: (query) => query.queryKey[0] !== KEY });
    },
    onError: (error) => {
      if (error instanceof ListChanged) rereadList();
    },
  });

  const answer = list.isError ? undefined : figures.data;
  // The figures on screen answer exactly what is chosen, and nothing is
  // being read again.
  const current = !!ask && asked === sent && !!answer && answer.given && !figures.isPlaceholderData &&
    !figures.isFetching && !figures.isError && !list.isFetching && !list.isError && !save.isPending;
  // While the other figure's answer is on its way, its label must not stand
  // over this one's amount.
  const compared = ask && answer && answer.given && answer.to === to && (to === "online" || typed !== null) ? answer : null;
  const difference = compared && moneySign(compared.adjustment) !== 0 ? amount(compared.adjustment) : null;
  const same = !!compared && !difference;

  const close = () => {
    if (!save.isPending) onClose();
  };
  /** Any change clears what the last Done or Record was refused for. */
  const change = (apply: () => void) => {
    save.reset();
    apply();
  };
  const { reset } = save;
  const tick = useCallback((id: string, checked: boolean) => {
    reset();
    setTicks((last) => new Map(last).set(id, checked));
  }, [reset]);
  const tickAll = (checked: boolean) =>
    change(() => setTicks((last) => new Map([...last, ...items.map((item) => [item.transaction_id, checked] as const)])));
  const pickStatement = () => {
    setChosen("statement");
    if (endingDate === null) setEndingDate(date);
  };

  const line = (label: string, value: string | null | undefined) => (
    <span className="flex max-w-60 justify-between gap-4 text-xs text-muted-foreground tabular-nums sm:text-[13px]">
      <span>{label}</span>
      <span>{value == null ? "—" : amount(value)}</span>
    </span>
  );
  const figureClass = "text-xl font-semibold leading-tight tracking-tight tabular-nums sm:text-2xl";
  const statementFields = (
    <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
      <label className="flex items-center gap-2 text-[13px] text-muted-foreground">
        Ending date
        <DateInput
          className="h-11 w-40 text-foreground"
          max={today}
          value={date}
          onCommit={(day) => change(() => {
            setChosen("statement");
            setEndingDate(day);
          })}
        />
      </label>
      <label className="flex items-center gap-2 text-[13px] text-muted-foreground">
        Ending balance
        <Input
          className="h-11 w-36 text-right text-foreground tabular-nums aria-invalid:border-destructive"
          inputMode="decimal"
          autoComplete="off"
          aria-invalid={(endingBalance.trim() !== "" && typed === null) || undefined}
          value={endingBalance}
          onChange={(e) => change(() => {
            pickStatement();
            setEndingBalance(e.target.value);
          })}
        />
      </label>
    </div>
  );
  const problem = save.error?.message ?? (figures.isFetching || list.isFetching ? null
    : list.error ? (to === "statement" && date > today ? "The ending date is in the future." : list.error.message)
      : figuresError?.message);

  return (
    <dialog
      ref={dialog}
      aria-labelledby={`${id}-title`}
      onCancel={(event) => {
        event.preventDefault();
        close();
      }}
      className="m-auto max-h-none w-full max-w-[760px] rounded-lg border border-border bg-card p-0 text-sm text-card-foreground shadow-lg backdrop:bg-foreground/40 sm:w-[calc(100%-2rem)]"
    >
      {/* The list scrolls; the whole dialog does only on a window too short
          for the rest, where the buttons stay at its foot. */}
      <div className="flex max-h-[calc(100dvh-2rem)] flex-col overflow-y-auto">
        <h2
          ref={title}
          id={`${id}-title`}
          tabIndex={-1}
          className="shrink-0 px-4 pt-4 text-lg font-semibold outline-none sm:px-6 sm:pt-5"
        >
          Reconcile {account.name}
        </h2>

        {!shown ? (
          <div className="shrink-0 px-4 py-4 sm:px-6">
            {list.error ? (
              <>
                <ErrorText>{list.error.message}</ErrorText>
                <Button type="button" variant="outline" className="mt-3 h-11" onClick={() => void list.refetch()}>
                  Try again
                </Button>
              </>
            ) : (
              <p role="status" className="text-muted-foreground">Loading…</p>
            )}
          </div>
        ) : (
          <>
            <section
              role={online ? "radiogroup" : "group"}
              aria-labelledby={`${id}-to`}
              className="shrink-0 px-4 pb-3 pt-3 sm:px-6 sm:pt-4"
            >
              <h3 id={`${id}-to`} className="mb-1 text-sm font-semibold">Reconcile to</h3>
              {online ? (
                <>
                  <label className="flex min-h-11 flex-wrap items-center gap-x-2.5">
                    <input
                      type="radio"
                      name={`${id}-to`}
                      className="size-[18px] shrink-0 accent-primary"
                      checked={to === "online"}
                      onChange={() => change(() => setChosen("online"))}
                    />
                    <span>Online balance</span>{" "}
                    <span className="font-semibold tabular-nums">{amount(online.balance)}</span>{" "}
                    <span className="text-[13px] text-muted-foreground">
                      as of {shortDay(online.balance_date, today)}
                    </span>
                  </label>
                  <div className="flex min-h-11 flex-wrap items-center gap-x-5">
                    <label className="flex min-h-11 items-center gap-2.5">
                      <input
                        type="radio"
                        name={`${id}-to`}
                        className="size-[18px] shrink-0 accent-primary"
                        checked={to === "statement"}
                        onChange={() => change(pickStatement)}
                      />
                      A statement
                    </label>
                    {to === "statement" && statementFields}
                  </div>
                </>
              ) : statementFields}
            </section>

            <section
              aria-label="Difference"
              className="grid shrink-0 grid-cols-2 items-center gap-x-4 gap-y-3 border-y border-border bg-background px-4 py-3 sm:grid-cols-[15rem_1fr_minmax(8rem,auto)] sm:gap-x-6 sm:px-6 sm:py-4"
            >
              <div className="flex min-w-0 flex-col gap-0.5">
                <span className="text-xs text-muted-foreground">Cleared in Purser, with what you ticked</span>
                <span className={cn(figureClass, "mb-1")}>{answer ? amount(answer.ledger_balance) : "—"}</span>
                {line("Cleared", answer?.cleared_balance)}
                {line(`Ticked · ${answer?.included_count ?? 0}`, answer?.included_total)}
              </div>
              <div className="max-sm:order-last max-sm:col-span-2" aria-live="polite" aria-atomic="true">
                {compared && (
                  <div className="flex items-center gap-2.5">
                    <span className="h-px flex-1 bg-border" />
                    {same ? (
                      <span className="inline-flex items-center gap-1.5 rounded-full bg-success-soft px-3.5 py-1.5 font-semibold text-success">
                        <Check size={14} aria-hidden /> Same
                      </span>
                    ) : (
                      <span className="whitespace-nowrap rounded-full border border-border bg-card px-3.5 py-1.5 font-semibold tabular-nums">
                        Difference {difference}
                      </span>
                    )}
                    <span className="h-px flex-1 bg-border" />
                  </div>
                )}
              </div>
              <div className="flex min-w-0 flex-col gap-0.5 self-start text-right sm:self-center">
                <span className="text-xs text-muted-foreground">
                  {to === "online" ? "Online balance" : "Statement balance"}
                </span>
                <span className={figureClass}>{compared ? amount(compared.target_balance) : "—"}</span>
                <span className="text-xs text-muted-foreground sm:text-[13px]">
                  {to === "online" && online
                    ? `as of ${shortDay(online.balance_date, today)}`
                    : date && `ending ${shortDay(date, today)}`}
                </span>
              </div>
            </section>

            <section
              aria-labelledby={`${id}-list`}
              className={cn("flex flex-col px-4 pt-3 sm:px-6 sm:pt-4", items.length > 0 && "min-h-44")}
            >
              <div className="mb-1 flex shrink-0 flex-wrap items-baseline justify-between gap-x-4">
                <h3 id={`${id}-list`} className="text-sm font-semibold">Not cleared</h3>
                {items.length > 0 && (
                  <p className="text-[13px] text-muted-foreground">
                    {items.length} dated on or before {shortDay(shown.as_of, today)}
                  </p>
                )}
              </div>
              {items.length === 0 ? (
                <p className="py-3 text-muted-foreground">
                  No transactions to clear on or before {shortDay(shown.as_of, today)}.
                </p>
              ) : (
                <div className="min-h-0 overflow-y-auto">
                  <table aria-labelledby={`${id}-list`} className="w-full border-separate border-spacing-0">
                    <thead className="sticky top-0 z-10 bg-card text-left text-xs text-muted-foreground [&_th]:border-b [&_th]:border-border [&_th]:py-1.5 [&_th]:font-normal">
                      <tr>
                        <th scope="col" className="w-11 !py-0">
                          <label className="flex h-9 w-11 items-center pointer-coarse:h-11">
                            <input
                              type="checkbox"
                              className="size-[18px] accent-primary"
                              aria-label="All"
                              ref={(box) => {
                                if (box) box.indeterminate = included.length > 0 && included.length < items.length;
                              }}
                              checked={included.length === items.length}
                              onChange={(e) => tickAll(e.target.checked)}
                            />
                          </label>
                        </th>
                        <th scope="col" className="pr-2">Date</th>
                        <th scope="col" className="pr-2">Payee</th>
                        <th scope="col" className="pr-2"><span className="sr-only">Kind</span></th>
                        <th scope="col" className="pr-1 text-right">Amount</th>
                      </tr>
                    </thead>
                    <tbody className="[&_td]:border-b [&_td]:border-border [&_tr:last-child_td]:border-b-0">
                      {items.map((item) => (
                        <ItemRow
                          key={item.transaction_id}
                          item={item}
                          ticked={isTicked(item)}
                          today={today}
                          currency={account.currency}
                          onTick={tick}
                        />
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          </>
        )}

        <div className="sticky bottom-0 z-20 shrink-0 border-t border-border bg-card px-4 py-3 sm:px-6 sm:py-4">
          {shown && problem && (
            <div className="mb-3 flex flex-wrap items-center gap-3">
              <p role="alert" className="text-destructive">{problem}</p>
              {!save.error && (
                <Button type="button" variant="outline" className="h-11" onClick={() => void (list.error ? list : figures).refetch()}>
                  Try again
                </Button>
              )}
            </div>
          )}
          <div className="flex flex-wrap items-center gap-3">
            {shown && (
              <>
                <Button type="button" className="h-11" disabled={!current || !same} onClick={() => save.mutate()}>
                  Done
                </Button>
                {difference && (
                  <Button
                    type="button"
                    variant="outline"
                    className="h-11"
                    disabled={!current}
                    onClick={() => save.mutate()}
                  >
                    Record {difference} as an adjustment
                  </Button>
                )}
              </>
            )}
            <Button type="button" variant="ghost" className="h-11" disabled={save.isPending} onClick={close}>
              Cancel
            </Button>
          </div>
        </div>
      </div>
    </dialog>
  );
}
