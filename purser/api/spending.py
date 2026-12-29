"""Spending reports over REST (#819): the MCP ``spending_summary`` tool's
classic mode for the Purser UI's Spending page and Overview.

One calculation (``ledger.spending_summary``) answers both, so a route call
and a tool call with the same arguments report the same groups, the same
``grand_total`` and the same ``truncated``. Totals keep the category-leg
sign: expense categories read positive for spending, income categories
negative for money received (``category=income``).
"""

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from purser import ledger
from purser.admin.auth import ReadToken
from purser.api.disclosure import Emits, disclose
from purser.api.posting_accounts import PostingAccountsQuery
from purser.db import DbSession, consistent_read
from purser.decimals import PlainDecimal
from purser.live.topics import BUDGETS, LEDGER, SCHEDULES, live

router = APIRouter(prefix="/spending", tags=["spending"])

GroupBy = Literal["category", "payee", "month"]


class SpendingGroupOut(BaseModel):
    key: str = Field(
        description="The group: a category path, a payee's name ('(none)' for rows "
        "without a payee) or a month 'YYYY-MM'."
    )
    name: str = Field(
        description="What to show: the category's name, the payee's name or the month."
    )
    path: str | None = Field(
        description="The category path (category grouping only): pass it as `category` "
        "to drill into its sub-categories."
    )
    has_children: bool = Field(
        description="The category has sub-categories to drill into (false for a payee, "
        "a month, and the subtree's own root when it is a group of its own)."
    )
    total: PlainDecimal = Field(
        description="Positive for spending in expense categories; income categories "
        "read negative for money received."
    )
    share_pct: int | None = Field(
        description="Whole percent of `grand_total`, half up (0 for a negative total); null "
        "when `grand_total` is not positive."
    )
    transaction_count: int
    previous: PlainDecimal | None = Field(
        description="With previous_start/previous_end: the group's total in that period, zero "
        "when it had none. Null when unknown (that period has more groups than the 200 "
        "largest and this is not one of them), without a previous period, and for a month."
    )
    change: PlainDecimal | None = Field(
        description="`total` less `previous`; null when `previous` is."
    )


class BalanceAdjustmentsOut(BaseModel):
    """The balance-adjustments category (`expenses.reconciliation_adjustments`,
    decision 182) beside a spending figure: where a reconcile posts its
    difference and an import's balance-only lines go. It corrects the record
    of a balance, so it is never spending or income and never in the totals
    beside it; `total` is in the report's sign (positive: money out)."""

    category: str
    total: PlainDecimal
    transaction_count: int


class SpendingSummaryOut(BaseModel):
    group_by: GroupBy
    start: date | None
    end: date | None
    category: str | None
    rollup: bool
    groups: list[SpendingGroupOut] = Field(
        description="The largest groups first (months in date order), at most `limit`."
    )
    grand_total: PlainDecimal = Field(
        description="Every matching group's total, even when `groups` is truncated."
    )
    group_count: int = Field(description="How many groups match, before `limit`.")
    truncated: bool
    balance_adjustments: BalanceAdjustmentsOut | None = Field(
        default=None,
        description="Balance adjustments in the same dates and account scope, outside `groups` "
        "and `grand_total` (decision 182). Null when `category` cannot hold them, or names them "
        "itself (then they are the report).",
    )


@router.get("/summary", dependencies=[disclose(Emits(payee=True))])
@live(LEDGER, SCHEDULES, BUDGETS)
def spending_summary(
    token: ReadToken,
    session: DbSession,
    account_filters: PostingAccountsQuery,
    group_by: Annotated[GroupBy, Query()] = "category",
    start: Annotated[date | None, Query(description="First day counted.")] = None,
    end: Annotated[date | None, Query(description="Last day counted.")] = None,
    category: Annotated[
        str | None,
        Query(
            description="A category subtree, e.g. expenses.dining. Without it every "
            "expense category counts; category=income gives money received instead."
        ),
    ] = None,
    rollup: Annotated[
        bool,
        Query(
            description="Category grouping only: group by the subtree's direct children "
            "(top-level categories without `category`) instead of each category path."
        ),
    ] = False,
    limit: Annotated[int, Query(ge=1, le=ledger.SPENDING_GROUPS_MAX)] = 20,
    previous_start: Annotated[
        date | None,
        Query(
            description="With previous_end: the earlier period each category or payee's "
            "`previous` and `change` are from."
        ),
    ] = None,
    previous_end: Annotated[date | None, Query()] = None,
) -> SpendingSummaryOut:
    """Spending grouped by category, payee or month: the MCP
    ``spending_summary`` tool's answer (its classic mode) over REST, with
    the grand total over every matching row however many groups are listed.
    Each group carries its share of that total and, with a previous period,
    its change from it, as the spending chart read gives its categories.
    Income for the same dates is the same call with ``category=income``."""
    if (previous_start is None) != (previous_end is None):
        raise HTTPException(422, "previous_start and previous_end go together")
    previous = None
    if previous_start is not None and previous_end is not None:
        if previous_end < previous_start:
            raise HTTPException(422, "previous_end must be >= previous_start")
        previous = (previous_start, previous_end)
        consistent_read(session)
    try:
        result = ledger.spending_summary(
            session,
            group_by=group_by,
            start=start,
            end=end,
            category_subtree=category,
            limit=limit,
            rollup=rollup,
            account_filters=account_filters,
            previous=previous,
        )
    except ledger.LedgerError as exc:  # a malformed category path (#214)
        raise HTTPException(422, str(exc)) from exc
    by_category = group_by == "category"
    labels = (
        ledger.category_labels(session, [g["key"] for g in result["groups"]]) if by_category else {}
    )
    groups = []
    for g in result["groups"]:
        label = labels.get(g["key"], {})
        groups.append(
            SpendingGroupOut(
                key=g["key"],
                name=label.get("name", g["key"]),
                path=g["key"] if by_category else None,
                has_children=bool(label.get("has_children")) and g["key"] != category,
                total=g["total"],
                share_pct=g["share_pct"],
                transaction_count=g["transaction_count"],
                previous=g["previous"],
                change=g["change"],
            )
        )
    return SpendingSummaryOut(
        group_by=group_by,
        start=start,
        end=end,
        category=category,
        rollup=rollup,
        groups=groups,
        grand_total=result["grand_total"],
        group_count=result["group_count"],
        truncated=result["truncated"],
        balance_adjustments=result["balance_adjustments"],
    )
