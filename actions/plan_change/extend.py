"""Funding reconfirmation and advanced fee extension (Drew 2026-12-16): a new end date written to Famly.

    proposal = propose(ExtendRequest(...))     # reads Famly, previews, stores a plan_update row
    (Slack Approve -> plan_update.approve(update_id))
    outcome  = commit(update_id, confirm=True)

"Ending plan" = the funded (or advance-discounted) plan that ends on HubSpot's current end date. "Next plan" = the
plan that starts the day after. INVOICES decide what happens, never today's date (January is invoiced in December):

  move         nothing on the next plan is invoiced: its start moves to the day after the new end date, even when it
               has started; Famly then moves the ending plan's end to meet it. A shorter end date is the same move.
  delete       as above, but the new end date reaches the child's actual end: every plan after the ending plan is
               deleted (backed up first) and the ending plan runs to the actual end.
  copy         some of the next plan is invoiced: it keeps the invoiced months. A copy of the ending plan starts on
               the 1st of the first month not invoiced, then a copy of the next plan starts after the new end date.
               Both are created running to the next plan's own end, so Famly trims the plan before each one (the join
               create_timeline and change of hours rely on).
  copy_to_end  copy, with the new end date at the child's actual end: only the plans after the next plan are deleted,
               and no second copy is made.

ADVANCED FEE (Drew 2026-12-16): the discount depends on the months paid for in advance (ADVANCED_RATES), so the new
period is ALWAYS its own plan: a copy of the ending plan with the new rate. The ending plan keeps its end and rate.
`move` = the next plan's start moves, then the new plan is created in between; `delete` = the later plans go, then the
new plan runs to the actual end; `copy` / `copy_to_end` as above, the first copy at the new rate. The months counted
are those the new plan covers (`advanceFrom` to `advanceTo`, exclusive): whole months, and 3, 6, 9 or 12 of them.

A new end date after the child's actual end is clipped to it, as create_timeline clips a funding period.

HARD ERRORS (ExtendError, nothing sent): see messages.HOLD_TEXT. The plans must differ ONLY in the funding (or the
advanced fee discount), or moving the line between them would change something nobody asked for. A copy keeps the
days, funded hours and discounts of the plan it copies; rounding adjustments are not carried (the approver is told).

WRITE GUARDS (PlanUpdateRefused, nothing sent): as leave.commit, and the whole decision is worked out AGAIN from
fresh plans, child dates and invoices just before the claim; any difference from what was approved refuses.
Every step is read back; the first that does not match stops the rest (needs_attention). Never retried.
Logs carry ids, dates and codes only.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

from actions.plan_estimate.runner import (DOUBLED_NOTE, PreviewBuildError, booked_products, build_preview_body,
                                           is_funded, products_on_funded, unsafe_to_send)
from actions.plan_update import editor as edit
from actions.plan_update import runner as plan_update
from actions.plan_update import store
from actions.plan_write import runner as plan_runner
from actions.plan_write.builder import NEW_PLAN_ID, new_plan_part_id

from .leave import DEFAULT_BACKUP_DIR, _day, _defaults, _summary

logger = logging.getLogger(__name__)

FUNDING, ADVANCED = "funding_reconfirmation", "advanced_fee_extension"
KINDS = (FUNDING, ADVANCED)
MOVE, DELETE, COPY, COPY_TO_END = "move", "delete", "copy", "copy_to_end"
ADVANCED_TITLE = "Advanced Fee Discount"     # create_timeline.engine.ADVANCED_FEE_DISCOUNT_TITLE
ADVANCED_RATES = {3: 0.025, 6: 0.05, 9: 0.075, 12: 0.1}      # whole months paid in advance -> discount (Drew 2026-12-16)
BOOKED_DAYS_ORDERING = 8                     # discount slot 9: a non-funded feature, never on a funded plan
# Fees for months before this were (partly) invoiced straight in Xero: Famly's invoices start 2026-12-01 and bill the
# next month. For an earlier month "no Famly invoice" does not mean "not invoiced".
FAMLY_BILLED_FROM = date(2027, 1, 1)
INVOICE_OPEN, INVOICE_CANCELLED, INVOICE_CREDIT_NOTE = 1, 2, 3


class ExtendError(ValueError):
    """The end date cannot be changed safely. Nothing was sent to Famly."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass
class ExtendRequest:
    child_id: str
    kind: str
    current_end: date       # inclusive, HubSpot's current end date
    new_end: date           # inclusive; the plans follow this one (the grace period end for funding)
    new_funding_end: date | None = None     # funding only: goes on the deal, never into the plans


@dataclass
class Proposal:
    update_id: str
    decision: dict
    periods: list[dict]     # [{"from", "to" (exclusive), "what": "ending" | "next", "estimate", "change"}]
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    months: list[list] = field(default_factory=list)    # advanced fee: month_estimates of the new plan's preview


# --------------------------------------------------------------------------- invoices
def read_child_invoices(child_id: str, rest, reads=None) -> list[dict]:
    """Every Famly invoice of every live bill payer of the child, at every site. Never a partial list: a site or a
    listing that cannot be read raises."""
    from actions.xero_sync.invoices import read_invoices
    if reads is None:
        from actions.onboard_dry_run.famly_reads import FamlyReads
        reads = FamlyReads()
    out, found = [], False
    for site_id in reads.site_ids():
        payers = reads.bill_payers(site_id)
        if payers is None:
            raise ExtendError("invoices_unreadable", "a site's bill payers could not be read")
        mine = [p.id for p in payers if child_id in p.children]
        if mine:
            found = True
            out += read_invoices(rest, site_id, mine)
    if not found:
        raise ExtendError("bill_payer_missing")
    return out


def invoiced_through(invoices: list[dict], child_id: str, since: date) -> date | None:
    """The last day on or after `since` covered by a plan fee line for the child on an open invoice (Famly's line
    dates are inclusive), else None. An unknown status or an unreadable fee line raises, and so does a month with no
    invoice BEFORE an invoiced one (`invoices_gap`): neither price is clearly right for it. Months before
    FAMLY_BILLED_FROM are not looked for (they were billed in Xero)."""
    last, billed = None, set()
    for inv in invoices:
        status = inv.get("status")
        if status in (INVOICE_CANCELLED, INVOICE_CREDIT_NOTE):
            continue
        if status != INVOICE_OPEN or not isinstance(inv.get("lines"), list):
            raise ExtendError("invoices_unreadable", "an invoice has an unknown status or no lines")
        for line in inv["lines"]:
            if not isinstance(line, dict):
                raise ExtendError("invoices_unreadable", "an invoice line is unreadable")
            if line.get("type") != "PLAN" or line.get("childId") not in (child_id, None, ""):
                continue
            start, end = _day(line.get("from")), _day(line.get("to"))
            if not line.get("childId") or start is None or end is None or end < start:
                raise ExtendError("invoices_unreadable", "a fee line has no child or no dates")
            if end < since:
                continue
            last = end if last is None else max(last, end)
            month = max(start, since).replace(day=1)
            while month <= end:
                billed.add(month)
                month = _next_month(month)
    if last is not None:
        month = max(since, FAMLY_BILLED_FROM).replace(day=1)
        while month <= last:
            if month not in billed:
                raise ExtendError("invoices_gap", month.isoformat()[:7])
            month = _next_month(month)
    return last


def _next_month(day: date) -> date:
    return date(day.year + day.month // 12, day.month % 12 + 1, 1)


# --------------------------------------------------------------------------- the plans
def _part(plan) -> dict:
    parts = (plan.raw or {}).get("planParts")
    if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict):
        raise ExtendError("several_plan_parts", str(plan.id))
    return parts[0]


def funding_of(node: dict) -> tuple | None:
    """The funding settings of a raw plan node, or None for a plan with no funded hours."""
    settings = node.get("publicFundingSettings")
    settings = settings if isinstance(settings, dict) else {}
    if not (settings.get("hours") or settings.get("minutes")):
        return None
    return (settings.get("method"), settings.get("hours") or 0, settings.get("minutes") or 0,
            settings.get("maxFundedMinutes"), tuple(sorted(map(str, settings.get("fundingTypeIds") or []))))


def content(node: dict) -> dict:
    """What a raw plan node charges for, without its dates and ids: compared before and after every write. Famly's
    automatic products are left out: it works them out itself."""
    parts = [p for p in node.get("planParts") or [] if isinstance(p, dict)]

    def rows(key: str, fields: tuple) -> list[str]:
        return sorted(repr([item.get(f) for f in fields]) for p in parts for item in p.get(key) or [])

    return {"days": rows("sessionBookings", ("sessionId", "day", "start", "end")), "funding": funding_of(node),
            "discounts": rows("discounts", ("title", "amount", "isPercent", "period")),
            "products": sorted(repr([b.get(f) for f in ("productId", "day", "amount")])
                               for p in parts for b in booked_products(p)),
            "billing": [_billing(p) for p in parts], "rules": node.get("ruleGroupId")}


def sent_content(node: dict) -> dict:
    """`content` of the plan once this server has saved or copied it: a funded plan loses any booked products."""
    return {**content(node), "products": []} if is_funded(node) else content(node)


def _billing(part: dict) -> tuple:
    billing = part.get("billing") or {}
    return (billing.get("id"), billing.get("weeksOfCare"), billing.get("invoices"), part.get("billingProfileId"),
            bool(part.get("termTimeOnly")))


def _times(part: dict) -> list[str]:
    return sorted(repr((b.get("day"), b.get("start"), b.get("end"))) for b in part.get("sessionBookings") or [])


def _discounts(part: dict, *, skip_booked_days: bool) -> tuple[list[str], bool]:
    """(every other discount as comparable text, whether the advanced fee discount is there)."""
    others, advanced = [], False
    for item in part.get("discounts") or []:
        if not isinstance(item, dict):
            raise ExtendError("plans_differ", "an unreadable discount")
        if item.get("title") == ADVANCED_TITLE:
            advanced = True
        elif not (skip_booked_days and item.get("ordering") == BOOKED_DAYS_ORDERING):
            others.append(repr(sorted((k, repr(v)) for k, v in item.items() if k not in ("id", "ordering"))))
    return sorted(others), advanced


def advanced_rate(plan) -> float:
    """The plan's Advanced Fee Discount as a fraction. Anything but one clear percentage raises."""
    found = [i for i in _part(plan).get("discounts") or [] if isinstance(i, dict) and i.get("title") == ADVANCED_TITLE]
    amount = found[0].get("amount") if len(found) == 1 else None
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0 < amount < 1 \
            or found[0].get("isPercent") is not True:
        raise ExtendError("advance_discount_unclear")
    return float(amount)


def advance_months(start: date, to: date) -> int:
    """Whole months from `start` to `to` (exclusive). Raises unless both are the 1st and the number has a rate."""
    if start.day != 1 or to.day != 1:
        raise ExtendError("advance_not_whole_months")
    months = (to.year - start.year) * 12 + to.month - start.month
    if months not in ADVANCED_RATES:
        raise ExtendError("advance_months_no_rate", str(months))
    return months


def month_estimates(plan, start: date, to: date) -> list[list]:
    """[["2027-01", Famly's estimate or None], ...] for each month from `start` to `to` (exclusive), discount already
    off. None = no single period of the plan (`planStates`, whose `to` is inclusive) covers the whole month."""
    out, month = [], start
    while month < to:
        after = _next_month(month)
        covering = [s for s in plan.plan_states or [] if _day(s.from_) is not None and _day(s.from_) <= month
                    and (_day(s.to) is None or _day(s.to) >= after - timedelta(days=1))]
        amount = covering[0].monthly_estimate if len(covering) == 1 else None
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            amount = None
        out.append([month.isoformat()[:7], amount])
        month = after
    return out


def months_total(months: list[list]) -> float | None:
    """The sum of the months, or None when any month has no estimate."""
    if not months or any(amount is None for _, amount in months):
        return None
    return float(sum((Decimal(str(amount)) for _, amount in months), Decimal(0)))


def check_pair(kind: str, ending, other, catalogue: Callable[[], dict]) -> None:
    """`ending` has the funding (or advanced discount), `other` does not, and nothing else differs."""
    from .reader import _map_days

    a, b = _part(ending), _part(other)
    funded_a, funded_b = funding_of(ending.raw), funding_of(other.raw)
    others_a, advanced_a = _discounts(a, skip_booked_days=kind == FUNDING)
    others_b, advanced_b = _discounts(b, skip_booked_days=kind == FUNDING)
    if kind == FUNDING:
        if funded_a is None or funded_b is not None:
            raise ExtendError("not_the_funded_end")
        if advanced_a != advanced_b:
            raise ExtendError("plans_differ", "the advanced fee discount")
        # Funded and non-funded plans book different session ids: compare the site and the day's slots.
        try:
            cat = catalogue()
            (label_a, _, days_a), (label_b, _, days_b) = _map_days(ending, {}, cat), _map_days(other, {}, cat)
        except plan_update.PlanUpdateError as exc:
            raise ExtendError(exc.code) from None
        same_days = label_a.split("/")[0] == label_b.split("/")[0] and days_a == days_b
    else:
        if not advanced_a or advanced_b:
            raise ExtendError("not_the_advanced_end")
        if funded_a != funded_b or (
                sent_content(ending.raw)["products"] != sent_content(other.raw)["products"]):
            raise ExtendError("plans_differ", "the funding or products")
        same_days = edit.booked_days(ending.raw) == edit.booked_days(other.raw)
    if not same_days:
        raise ExtendError("plans_differ", "the days")
    if others_a != others_b:
        raise ExtendError("plans_differ", "the other discounts")
    if _times(a) != _times(b):
        raise ExtendError("plans_differ", "the session times")
    if _billing(a) != _billing(b) or (a.get("chargeRuleExemptions") or []) != (b.get("chargeRuleExemptions") or []):
        raise ExtendError("plans_differ", "the billing")
    for key in ("ruleGroupId", "pricingGroupId"):
        if (ending.raw.get(key) or None) != (other.raw.get(key) or None):
            raise ExtendError("plans_differ", key)


def _iso(day: date | None) -> str | None:
    return day.isoformat() if day else None


def spans(plans: list) -> list[list]:
    """[[from, to (exclusive) or None]] of every plan, earliest first."""
    return sorted(([str(p.from_ or "")[:10], str(p.to or "")[:10] or None] for p in plans), key=lambda s: s[0])


def decide(request: ExtendRequest, plans: list, child_end: date | None, invoices: list[dict],
           catalogue: Callable[[], dict], today: date) -> dict:
    """What to write, from the facts alone (pure). Raises ExtendError. Dates are ISO; every `to` is exclusive."""
    if request.kind not in KINDS:
        raise ExtendError("not_supported_yet")
    if request.new_end == request.current_end:
        raise ExtendError("end_date_unchanged")
    if request.new_end < today:
        raise ExtendError("new_end_past")
    if any(_day(p.from_) is None for p in plans):
        raise ExtendError("plan_without_start")
    ordered = sorted(plans, key=lambda p: _day(p.from_))
    boundary = request.current_end + timedelta(days=1)
    new_start = request.new_end + timedelta(days=1)
    ending = [p for p in ordered if _day(p.to) == boundary]
    following = [p for p in ordered if _day(p.from_) >= boundary]
    if len(ending) != 1 or any(_day(p.from_) < boundary and p is not ending[0]
                               and (_day(p.to) is None or _day(p.to) > boundary) for p in ordered):
        raise ExtendError("end_date_differs")
    ending = ending[0]
    if not following:
        raise ExtendError("no_next_plan")
    nxt, later = following[0], following[1:]
    if _day(nxt.from_) != boundary:
        raise ExtendError("end_date_differs")
    if any(_day(a.to) != _day(b.from_) for a, b in zip(following, later)):
        raise ExtendError("plans_not_joined")
    check_pair(request.kind, ending, nxt, catalogue)

    last_to = _day(ordered[-1].to)
    child_to = child_end + timedelta(days=1) if child_end else None
    ends = {d for d in (last_to, child_to) if d is not None}
    to_end = bool(ends) and new_start >= min(ends)
    if to_end and len(ends) > 1:
        raise ExtendError("actual_end_unclear")
    final_to = ends.pop() if to_end else None
    if final_to is not None and final_to <= boundary:
        raise ExtendError("child_ends_before")      # "extending" would cut the ending plan short
    nxt_to = _day(nxt.to)

    extending = new_start > boundary
    if request.kind == ADVANCED and not extending:
        raise ExtendError("advance_shorter")        # fewer months earn another rate: a refund question, not a date
    since = min(new_start, boundary)
    through = invoiced_through(invoices, request.child_id, since)
    if through is None and since < FAMLY_BILLED_FROM:
        raise ExtendError("invoices_before_famly")
    out: dict[str, Any] = {
        "endingId": str(ending.id), "endingFrom": _iso(_day(ending.from_)), "nextId": str(nxt.id),
        "boundary": _iso(boundary), "newStart": _iso(new_start), "invoicedTo": _iso(through), "copyFrom": None,
        "nextTo": _iso(nxt_to), "finalTo": _iso(final_to), "deleteIds": []}
    untouched = [p for p in ordered if p is not ending and p is not nxt]

    if not extending:
        if through is not None:
            raise ExtendError("shorter_end_invoiced")
        if new_start <= today or new_start <= _day(ending.from_) or to_end:
            raise ExtendError("shorter_end_refused")
    elif to_end:
        for plan in later:
            check_pair(request.kind, ending, plan, catalogue)
    elif nxt_to is not None and new_start >= nxt_to:
        raise ExtendError("passes_another_plan")

    if through is None:
        if to_end:
            out.update(path=DELETE, deleteIds=[str(p.id) for p in following])
            expected = spans([p for p in untouched if p not in later])
        else:
            out["path"] = MOVE
            expected = spans(untouched) + [[_iso(new_start), _iso(nxt_to)]]
        stop = _iso(final_to if to_end else new_start)
        expected += [[out["endingFrom"], _iso(boundary)], [_iso(boundary), stop]] if request.kind == ADVANCED \
            else [[out["endingFrom"], stop]]
    else:
        copy_from = _next_month(through)
        limit = min(d for d in (new_start, final_to, nxt_to) if d is not None)
        if copy_from >= limit:
            raise ExtendError("extension_all_invoiced")
        out["copyFrom"] = _iso(copy_from)
        kept = [_iso(boundary), _iso(copy_from)]
        if to_end:
            out.update(path=COPY_TO_END, deleteIds=[str(p.id) for p in later])
            keep = [p for p in untouched if p not in later] + [ending]
            expected = spans(keep) + [kept, [_iso(copy_from), _iso(final_to)]]
        else:
            out["path"] = COPY
            expected = spans(untouched + [ending]) + [
                kept, [_iso(copy_from), _iso(new_start)], [_iso(new_start), _iso(nxt_to)]]
    if request.kind == FUNDING and extending and out["path"] in (MOVE, DELETE) and products_on_funded(ending.raw):
        # Famly stretches this plan itself, so its booked products would stay, charged twice for longer.
        raise ExtendError("funded_plan_has_products")
    if request.kind == ADVANCED:
        start, stop = _day(out["copyFrom"]) or boundary, final_to if to_end else new_start
        months = advance_months(start, stop)
        out.update(advanceFrom=_iso(start), advanceTo=_iso(stop), months=months, rate=ADVANCED_RATES[months],
                   oldRate=advanced_rate(ending))
    out["expected"] = sorted(expected, key=lambda s: s[0])
    return out


def copy_body(plan, start: str, to: str | None, note: str, rate: float | None = None) -> tuple[dict, bool]:
    """(`{"plan": ...}` for a NEW plan copied from `plan` with other dates, rounding adjustments dropped?). `rate`:
    the copy's Advanced Fee Discount, in place of the one it has."""
    try:
        node = build_preview_body(plan, date.fromisoformat(start))["plan"]
    except PreviewBuildError as exc:
        raise ExtendError("plan_incomplete", str(exc)) from None
    dropped = False
    for part in node["planParts"]:
        part["planPartId"] = new_plan_part_id()
        dropped = dropped or bool(part["totalAdjustments"])
        part["totalAdjustments"] = []
        if rate is not None:
            part["discounts"] = [{**i, "amount": rate} if i.get("title") == ADVANCED_TITLE else i
                                 for i in part["discounts"]]
    node.update({"id": NEW_PLAN_ID, "from": start, "to": to, "note": note})
    return {"plan": node}, dropped


# --------------------------------------------------------------------------- propose
def _facts(request: ExtendRequest, rest, reader, invoices, catalogue, today):
    """(decision, plans) from fresh reads."""
    if catalogue is None:
        from integrations import session_catalogue
        catalogue = session_catalogue._read
    plans = reader(request.child_id).plans
    try:
        _, child_end = _summary(rest, request.child_id)
    except Exception:  # noqa: BLE001 - REST error text can carry a body
        raise ExtendError("child_summary_unreadable") from None
    try:
        rows = (invoices or read_child_invoices)(request.child_id, rest)
    except ExtendError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("PLAN END invoices child_id=%s failed: %s", request.child_id, type(exc).__name__)
        raise ExtendError("invoices_unreadable") from None
    return decide(request, plans, child_end, rows, catalogue, today), plans


def _preview_create(body: dict, rest, version: int, warnings: list[str]):
    """Famly's preview of a new plan, checked to be the plan that was asked for."""
    preview = plan_runner.preview(body, version, client=rest)
    node = body["plan"]
    if preview.plan is None:
        raise ExtendError("preview_empty")
    if spans([preview.plan]) != [[node["from"], node["to"]]]:
        raise ExtendError("preview_dates_differ")
    if content(preview.plan.raw) != content(node):
        raise ExtendError("preview_differs")
    warnings += [f"{w.key}: {w.warning.title or w.warning.message or ''}" for w in preview.warnings]
    return preview.plan


def propose(request: ExtendRequest, *, settings=None, rest=None, reader: Callable | None = None,
            invoices: Callable | None = None, catalogue: Callable | None = None, today=None,
            version: int = plan_update.PLAN_VERSION) -> Proposal:
    """Decide the change, have Famly preview it, store it. Never writes."""
    settings, rest, reader = _defaults(settings, rest, reader, version)
    if settings.mode not in ("dry", "live"):
        raise plan_update.PlanUpdateRefused(f"PLAN_UPDATE_MODE is {settings.mode!r}; needs dry or live")
    today = plan_update._today(today)
    d, plans = _facts(request, rest, reader, invoices, catalogue, today)
    by_id = {str(p.id): p for p in plans}
    ending, nxt = by_id[d["endingId"]], by_id[d["nextId"]]
    creates, notes, warnings, months = [], [], [], []
    advanced, dropped = request.kind == ADVANCED, False
    try:
        if d["deleteIds"]:
            edit.check_delete(plans, _last_kept_day(d), today, started_ok=True)
        if d["path"] == MOVE:
            edit.move_plan_start(edit.PlanEditRest(rest), nxt, _day(d["newStart"]), today=today, confirm=False,
                                 plans=plans, started_ok=True)
        elif d["path"] == DELETE and not advanced:          # Famly cannot preview the end while the later plans exist
            edit.check_end(ending, _day(d["finalTo"]), today,
                           [p for p in plans if str(p.id) not in d["deleteIds"]], ended_ok=True)
    except edit.EditRefused as exc:
        logger.info("PLAN END refused child_id=%s: %s", request.child_id, exc)
        raise ExtendError("plan_edit_refused", str(exc)) from None

    def period(start, to, what, estimate, change):
        return {"from": start, "to": to, "what": what, "estimate": estimate, "change": change}

    def new_plan(to):
        """The first new plan (a copy of the ending plan), previewed: (body, estimate, rounding dropped?)."""
        start = d["advanceFrom"] if advanced else d["copyFrom"]
        body, lost = copy_body(ending, start, to, note, d["rate"] if advanced else None)
        shown = body
        if d["deleteIds"] and d["path"] in (DELETE, COPY_TO_END):
            # previewed up to the first plan still there; created to the actual end
            shown = {"plan": {**body["plan"], "to": d["nextTo"]}}
        made = _preview_create(shown, rest, version, warnings)
        if advanced:
            months.extend(month_estimates(made, _day(d["advanceFrom"]), _day(d["advanceTo"])))
        return body, made.monthly_estimate, lost

    note = f"{'Funding' if request.kind == FUNDING else 'Advanced fee'} extended to {request.new_end.isoformat()}"
    e_est, n_est = ending.monthly_estimate, nxt.monthly_estimate
    if advanced and d["path"] in (MOVE, DELETE):
        first, new_est, dropped = new_plan(d["advanceTo"])
        creates.append(first)
        periods = [period(d["endingFrom"], d["boundary"], "ending", e_est, "not changed"),
                   period(d["advanceFrom"], d["advanceTo"], "new", new_est, "new plan")]
        if d["path"] == MOVE:
            periods.append(period(d["newStart"], d["nextTo"], "next", n_est, "start moved"))
    elif d["path"] == MOVE:
        periods = [period(d["endingFrom"], d["newStart"], "ending", e_est, "end moved"),
                   period(d["newStart"], d["nextTo"], "next", n_est, "start moved")]
    elif d["path"] == DELETE:
        periods = [period(d["endingFrom"], d["finalTo"], "ending", e_est, "end moved")]
    else:
        to_end = d["path"] == COPY_TO_END
        first, new_est, dropped = new_plan(d["finalTo"] if to_end else d["nextTo"])
        creates.append(first)
        periods = [period(d["boundary"], d["copyFrom"], "next", n_est, "kept, already invoiced"),
                   period(d["copyFrom"], d["finalTo"] if to_end else d["newStart"], "new" if advanced else "ending",
                          new_est, "new plan")]
        if not to_end:
            second, dropped2 = copy_body(nxt, d["newStart"], d["nextTo"], note)
            creates.append(second)
            dropped = dropped or dropped2
            periods.append(period(d["newStart"], d["nextTo"], "next",
                                  _preview_create(second, rest, version, warnings).monthly_estimate, "new plan"))
    if dropped:
        notes.append("Rounding adjustments are not carried over to the new plans; totals are Famly's own.")
    if request.kind == FUNDING and content(ending.raw)["products"] != content(nxt.raw)["products"]:
        notes.append("The funded plan and the plan without funding have different add-on products (e.g. meals, "
                     "activities); each period keeps its own plan's products.")
    if d["invoicedTo"] is None and _day(nxt.from_) <= today:
        warnings.append("The next plan has already started, but no Famly invoice for it was found. If it was invoiced "
                        "(e.g. to a bill payer since removed from the child), reject this.")
    if any(products_on_funded(p.raw) for p in (ending, nxt)):
        warnings.append(DOUBLED_NOTE)
    if d["finalTo"] and d["newStart"] != d["finalTo"]:
        notes.append("The new end date is after the child's actual end, so it stops at the actual end.")
    body = {"kind": request.kind, "childId": request.child_id, "currentEnd": request.current_end.isoformat(),
            "newEnd": request.new_end.isoformat(), "newFundingEnd": _iso(request.new_funding_end), "decision": d, "creates": creates,
            "months": months}
    row = store.Update(update_id=str(uuid.uuid4()), child_id=request.child_id,
                       effective_date=request.new_end.isoformat(), old_plan_id=d["endingId"],
                       fingerprint=plan_update.fingerprint(plans), body=body, status=store.PREVIEWED,
                       created_at=datetime.now(timezone.utc).isoformat())
    store.save(row)
    logger.info("PLAN END PREVIEWED update_id=%s child_id=%s kind=%s path=%s new_end=%s deletes=%d", row.update_id,
                request.child_id, request.kind, d["path"], body["newEnd"], len(d["deleteIds"]))
    return Proposal(row.update_id, d, periods, notes, list(dict.fromkeys(warnings)), months)


def stored_request(update_id: str | None) -> ExtendRequest | None:
    """The approved request as stored with its preview, or None when the row is missing or of another kind."""
    row = store.get(update_id) if update_id else None
    body = row.body if row is not None and isinstance(row.body, dict) else {}
    if body.get("kind") not in KINDS:
        return None
    return ExtendRequest(row.child_id, body["kind"], date.fromisoformat(body["currentEnd"]),
                         date.fromisoformat(body["newEnd"]), _day(body.get("newFundingEnd")))


@dataclass
class Advance:
    """What the advanced fee invoice should cover, for the message once the extension is in Famly."""
    start: date
    to: date                    # exclusive
    rate: float
    months: list[list]          # as saved in Famly; the approved figures when `read` is False
    approved: list[list]
    read: bool


def saved_advance(update_id: str | None, reader: Callable | None = None,
                  version: int = plan_update.PLAN_VERSION) -> Advance | None:
    """The new plan's months read back from Famly (read-only). None when the row is not an advanced fee extension."""
    row = store.get(update_id) if update_id else None
    body = row.body if row is not None and isinstance(row.body, dict) else {}
    if body.get("kind") != ADVANCED:
        return None
    d, approved = body["decision"], body["months"]
    start, to = _day(d["advanceFrom"]), _day(d["advanceTo"])
    months, read = approved, False
    try:
        if reader is None:
            _, _, reader = _defaults(None, None, None, version)
        plan = edit.plan_on_span(reader(row.child_id).plans, d["advanceFrom"], d["advanceTo"])
        if plan is not None and content(plan.raw) == content(body["creates"][0]["plan"]):
            months, read = month_estimates(plan, start, to), True
    except Exception as exc:  # noqa: BLE001 - the plans are written; the message says the figures are the approved ones
        logger.warning("PLAN END months update_id=%s not read: %s", update_id, type(exc).__name__)
    return Advance(start, to, d["rate"], months, approved, read)


def _last_kept_day(d: dict) -> date:
    """Plans that start after this day are the ones to delete: after the ending plan, or after the next plan."""
    boundary = date.fromisoformat(d["boundary"])
    return boundary - timedelta(days=1) if d["path"] == DELETE else boundary


# --------------------------------------------------------------------------- commit
class _Stop(Exception):
    """A step failed or did not read back: the code for the row. Nothing more is sent."""


def commit(update_id: str, *, confirm: bool, settings=None, rest=None, reader: Callable | None = None,
           invoices: Callable | None = None, catalogue: Callable | None = None, today=None, backup_dir=None,
           version: int = plan_update.PLAN_VERSION) -> plan_update.CommitOutcome:
    """Write an approved end date change. Every guard runs before anything is sent; never retried."""
    settings, rest, reader = _defaults(settings, rest, reader, version)
    refused = plan_update.PlanUpdateRefused
    if settings.mode != "live":
        raise refused(f"PLAN_UPDATE_MODE is {settings.mode!r}; needs live")
    if not settings.commit_enabled:
        raise refused("COMMIT_ENABLED is not true")
    if confirm is not True:
        raise refused("confirm=True is required")
    row = store.get(update_id)
    if row is None:
        raise refused("no such update")
    body = row.body if isinstance(row.body, dict) else {}
    if body.get("kind") not in KINDS or body.get("childId") != row.child_id:
        raise refused("the stored row is not an end date change for this child")
    if row.status != store.APPROVED:
        raise refused(f"the update is {row.status}, not approved")
    if row.is_expired:
        raise refused("the approval window has passed; preview again")
    if any(plan_runner.child_id_of(c) != row.child_id for c in body["creates"]):
        raise refused("a stored plan body is for another child")
    if any(unsafe_to_send(c["plan"]) for c in body["creates"]):
        raise refused("a stored plan body books products on a funded plan; preview again")
    today = plan_update._today(today)
    request = stored_request(update_id)
    try:
        d, plans = _facts(request, rest, reader, invoices, catalogue, today)
        if d["deleteIds"]:
            edit.check_delete(plans, _last_kept_day(d), today, started_ok=True)
    except (ExtendError, edit.EditRefused) as exc:
        raise refused(f"a check failed since the preview ({exc}); preview again") from None
    if plan_update.fingerprint(plans) != row.fingerprint:
        raise refused("the child's plans changed since the preview; preview again")
    if d != body["decision"]:
        raise refused("the invoices or the child's dates changed since the preview; preview again")
    if not store.claim_for_commit(update_id):
        raise refused("another commit claimed this update")

    logger.info("PLAN END COMMITTING update_id=%s child_id=%s path=%s", update_id, row.child_id, d["path"])
    code = None
    try:
        _write(d, body["creates"], plans, rest, reader, row.child_id, today, backup_dir or DEFAULT_BACKUP_DIR,
               version, update_id)
    except _Stop as exc:
        code = str(exc)
    status = store.NEEDS_ATTENTION if code else store.COMMITTED
    store.move(update_id, store.COMMITTING, status, detail=code)
    logger.info("PLAN END %s update_id=%s child_id=%s code=%s", status.upper(), update_id, row.child_id, code or "-")
    return plan_update.CommitOutcome(status, detail=code)


def _step(code: str, update_id: str, call: Callable) -> Any:
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 - recorded, never retried
        logger.error("PLAN END %s update_id=%s error=%s", code, update_id, type(exc).__name__)
        raise _Stop(code) from None


def _write(d: dict, creates: list[dict], plans: list, rest, reader, child_id: str, today: date, backup_dir,
           version: int, update_id: str) -> None:
    def read() -> list:
        return _step("end_unreadable", update_id, lambda: reader(child_id).plans)

    # What each plan that stays must still charge for at the end, by its start date (dates and ids may change).
    kept = {str(p.from_)[:10]: content(p.raw) for p in plans if str(p.id) not in d["deleteIds"]}
    if d["path"] == MOVE:
        kept.pop(d["boundary"])
        kept[d["newStart"]] = sent_content(next(p for p in plans if str(p.id) == d["nextId"]).raw)
    if d["path"] == MOVE:
        nxt = next(p for p in plans if str(p.id) == d["nextId"])
        _step("end_move_failed", update_id, lambda: edit.move_plan_start(
            edit.PlanEditRest(rest), nxt, _day(d["newStart"]), today=today, confirm=True, plans=plans,
            started_ok=True))
    if d["deleteIds"]:
        doomed = {str(p.id) for p in edit.check_delete(plans, _last_kept_day(d), today, started_ok=True)}
        if doomed != set(d["deleteIds"]):
            raise _Stop("end_deletes_changed")
        _step("end_delete_failed", update_id, lambda: edit.delete_plans_after(
            edit.PlanDeleteRest(rest), plans, _last_kept_day(d), today=today, confirm=True, backup_dir=backup_dir,
            started_ok=True))
        plans = read()
        if {str(p.id) for p in plans} & doomed:
            raise _Stop("end_delete_not_done")
    advanced = "rate" in d          # its ending plan keeps its end: the new plan takes over from there
    if d["path"] == DELETE and not advanced:
        # Found by its start: Famly may give it a new id, or move its end, once the next plan is gone.
        ending = [p for p in plans if str(p.from_ or "")[:10] == d["endingFrom"]]
        if len(ending) != 1:
            raise _Stop("end_set_failed")
        if str(ending[0].to or "")[:10] != d["finalTo"]:
            _step("end_set_failed", update_id, lambda: edit.set_plan_end(
                edit.PlanEditRest(rest), ending[0], _day(d["finalTo"]), today=today, confirm=True, plans=plans,
                ended_ok=True))
            kept[d["endingFrom"]] = sent_content(ending[0].raw)
    failed, not_set = ("end_advance_failed", "end_advance_not_set") if advanced and d["path"] in (MOVE, DELETE) else (
        "end_create_failed", "end_create_not_set")
    for number, create in enumerate(creates):
        node = create["plan"]
        _step(failed if number == 0 else "end_second_create_failed", update_id,
              lambda body=create: plan_runner.commit(body, version, confirm=True, allowed_child_ids={child_id},
                                                     client=rest))
        kept[node["from"]] = content(node)
        made = edit.plan_on_span(read(), node["from"], node["to"])
        if made is None or content(made.raw) != content(node):
            raise _Stop(not_set if number == 0 else "end_second_create_not_set")
    after = read()
    if spans(after) != d["expected"]:
        raise _Stop("end_not_set")
    if {str(p.from_)[:10]: content(p.raw) for p in after} != kept:
        raise _Stop("end_content_changed")
