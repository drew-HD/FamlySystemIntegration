"""Plan changes, step 5 (read only): read and check the three HubSpot change groups on a deal.

    change of hours        change_of_hours=Yes, change_of_hours_start_date, monday..saturday__change_of_hours_,
                           change_of_hours_approval (Yes/No)
    funding reconfirmation funding_reconfirmation_received=Yes, _new_grace_period_end, _new_end_date, _approval
                           (the grace period end is the end date that counts, Drew 2026-12-03: the new grace
                           period end is compared with grace_period_end_date; the new funding end goes on the deal
                           once applied, as the next reconfirmation due date)
    advanced fee extension advanced_fee_extension_requested=Yes, _new_end_date, _approval
                           (compared with advanced_fee_discount_end_date)
    leave date             end_date (the Leave Date, the last day in care), leave_reasons (multi-checkbox; sent in
                           Famly's note, reason always "Other"), leave_date_approved (Yes/No). Written by actions/plan_change/leave.py (Drew 2026-12-07).

Change of hours becomes a `plan_update.UpdateRequest`: the plan in force on the change date is read from Famly
(read-only), the ONE session-catalogue node (institution + funded branch/variant) holding all of its sessions is
found, and each new day's slot is mapped through that same node. Every plan that starts after the change date gets
the new days too, mapped through ITS OWN node (Drew 2026-12-07). Nothing is guessed: any doubt is a hard error.
The two end-date groups become an `extend.ExtendRequest` (Drew 2026-12-16; Famly's side is checked by
extend.propose). Their approval value is "Approved", not "Yes" (`is_approved`). A new end date may be earlier than
the current one (Drew 2026-12-03): shown as shortened; the same date = nothing to change.

Nothing here writes to Famly or HubSpot, and nothing calls a preview. Output carries ids, codes and dates only
(never names).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable

from actions.plan_update import runner as plan_update

WEEKDAYS = (("monday", "MONDAY"), ("tuesday", "TUESDAY"), ("wednesday", "WEDNESDAY"),
            ("thursday", "THURSDAY"), ("friday", "FRIDAY"))
SATURDAY = "saturday__change_of_hours_"
CHANGE_OF_HOURS_DAYS = tuple(f"{key}__change_of_hours_" for key, _ in WEEKDAYS)
# HubSpot option values (lowercased) -> session-catalogue slot; "none" = not attending that day.
SLOTS = {"morning": "morning", "afternoon": "afternoon", "full day": "full_day", "none": None}

PROPS = (
    "change_of_hours", "change_of_hours_start_date", "change_of_hours_approval",
    *CHANGE_OF_HOURS_DAYS, SATURDAY,
    "funding_reconfirmation_received", "funding_reconfirmation_new_end_date",
    "funding_reconfirmation_new_grace_period_end", "funding_reconfirmation_approval", "grace_period_end_date",
    "funding_end_date",
    "advanced_fee_extension_requested", "advanced_fee_extension_new_end_date",
    "advanced_fee_extension_approval", "advanced_fee_discount_end_date",
    "end_date", "leave_reasons", "leave_date_approved",
)
ADHOC_PIPELINE = "ad hoc"


@dataclass
class ChangeSet:
    kind: str
    status: str = "none"          # none (not asked for) | ok | no_change | error
    approval: str | None = None
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    data: dict = field(default_factory=dict)
    request: Any = None           # plan_update.UpdateRequest, leave.LeaveRequest or extend.ExtendRequest

    def fail(self, code: str) -> "ChangeSet":
        self.errors.append(code)
        self.status = "error"
        return self

    def as_dict(self) -> dict:
        out = {"kind": self.kind, "status": self.status, "approval": self.approval}
        for key in ("errors", "notes", "data"):
            if getattr(self, key):
                out[key] = getattr(self, key)
        if isinstance(self.request, plan_update.UpdateRequest):
            out["request"] = {
                "child_id": self.request.child_id,
                "effective_date": self.request.effective_date.isoformat(),
                "sessions": [{"session_id": s.session_id, "day": s.day} for s in self.request.sessions or []],
                "later": [{"plan_id": item.plan_id,
                           "sessions": [{"session_id": c.session_id, "day": c.day} for c in item.sessions]}
                          for item in self.request.later or []],
            }
        return out


def _s(value: Any) -> str:
    return "" if value is None else str(value).strip()


def is_approved(change: "ChangeSet") -> bool:
    """The deal's approval value for this kind: Yes/No, or Pending/Approved/Rejected for the two end dates."""
    want = "approved" if change.kind in ("funding_reconfirmation", "advanced_fee_extension") else "yes"
    return _s(change.approval).lower() == want


def _yes(value: Any) -> bool:
    return _s(value).lower() == "yes"


def parse_date(value: Any) -> date | None:
    """A HubSpot date property: 'YYYY-MM-DD' (or a longer ISO string) or epoch milliseconds. Empty = None.
    Raises ValueError when it is neither."""
    text = _s(value)
    if not text:
        return None
    if text.isdigit():
        return datetime.fromtimestamp(int(text) / 1000, tz=timezone.utc).date()
    return date.fromisoformat(text[:10])


def _date_or_fail(change: ChangeSet, deal: dict, prop: str, code: str) -> date | None:
    try:
        return parse_date(deal.get(prop))
    except ValueError:
        change.fail(f"{code}_unreadable")
        return None


# --------------------------------------------------------------------------- session catalogue
def catalogue_nodes(catalogue: dict) -> list[tuple[str, dict]]:
    """(label, slot -> session id) for every institution's non-funded branch and funded variant."""
    out = []
    for code, entry in sorted((catalogue.get("institutions") or {}).items()):
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("non_funded"), dict):
            out.append((f"{code}/non_funded", entry["non_funded"]))
        for variant, node in sorted((entry.get("funded") or {}).items()):
            if isinstance(node, dict):
                out.append((f"{code}/funded/{variant}", node))
    return out


def node_for_sessions(catalogue: dict, session_ids: set[str]) -> tuple[str, dict]:
    """The ONE catalogue node holding every one of the plan's sessions, else PlanUpdateError."""
    found = [(label, node) for label, node in catalogue_nodes(catalogue)
             if session_ids <= {str(v) for v in node.values() if v}]
    if not found:
        raise plan_update.PlanUpdateError("sessions_not_in_catalogue", "no catalogue node holds the plan's sessions")
    if len(found) > 1:
        raise plan_update.PlanUpdateError("sessions_in_several_nodes", ", ".join(label for label, _ in found))
    return found[0]


def _booked(plan) -> list:
    bookings = [b for part in plan.plan_parts for b in part.session_bookings]
    return bookings or list(plan.session_bookings)


# --------------------------------------------------------------------------- the three groups
def change_of_hours(deal: dict, child_id: str | None, today: date, plans_reader: Callable,
                    catalogue: Callable[[], dict]) -> ChangeSet:
    change = ChangeSet("change_of_hours", approval=_s(deal.get("change_of_hours_approval")) or None)
    if not _yes(deal.get("change_of_hours")):
        return change
    change.status = "ok"
    start = _date_or_fail(change, deal, "change_of_hours_start_date", "start_date")
    if start is None and not change.errors:
        change.fail("start_date_missing")
    elif start is not None and start < today:
        change.fail("start_date_past")
    slots: dict[str, str | None] = {}
    for (key, day), prop in zip(WEEKDAYS, CHANGE_OF_HOURS_DAYS):
        raw = _s(deal.get(prop)).lower()
        if not raw:
            change.fail(f"{key}_missing")
        elif raw not in SLOTS:
            change.fail(f"{key}_unknown_value")
        else:
            slots[day] = SLOTS[raw]
    if _s(deal.get(SATURDAY)).lower() not in ("", "none"):
        change.fail("saturday_not_supported")
    if len(slots) == len(WEEKDAYS) and not any(slots.values()):
        change.fail("no_days_booked")
    if not child_id:
        change.fail("no_famly_childid")
    if start is not None:
        change.data["start_date"] = start.isoformat()
    change.data["days"] = {day: slot or "none" for day, slot in slots.items()}
    if change.errors:
        return change
    try:
        plans = plans_reader(child_id).plans
        plan, _ = plan_update.select_plans(plans, start)
        cat = catalogue()
        label, sessions, old_days = _map_days(plan, slots, cat)
        later_plans = sorted((p for p in plans if plan_update._day(p.from_) > start),
                             key=lambda p: plan_update._day(p.from_))
        later = []
        for other in later_plans:
            other_label, other_sessions, other_old = _map_days(other, slots, cat)
            later.append(plan_update.LaterDays(str(other.id), other_sessions))
            change.data.setdefault("later_plans", []).append(
                {"plan_id": str(other.id), "from": str(other.from_ or "")[:10], "catalogue_node": other_label,
                 "old_days": other_old})
    except plan_update.PlanUpdateError as exc:
        return change.fail(exc.code)
    change.data.update(plan_in_force=str(plan.id), catalogue_node=label, old_days=old_days)
    change.request = plan_update.UpdateRequest(child_id, start, sessions=sessions, later=later)
    return change


def _map_days(plan, slots: dict, catalogue: dict) -> tuple[str, list, dict]:
    """(catalogue node label, [SessionChoice], old days): the new days mapped through the ONE catalogue node holding
    all of `plan`'s current sessions (each plan its own node: a later plan may be another funding variant). Old days:
    {weekday: slot, "slot+slot" when a day books two, or "none"} as the plan books them now (for the approval)."""
    booked = [b for b in _booked(plan) if b.session_id]
    current = {str(b.session_id) for b in booked}
    if not current:
        raise plan_update.PlanUpdateError("plan_without_sessions", f"plan {plan.id} books no session")
    label, node = node_for_sessions(catalogue, current)
    slot_of = {_s(sid): slot for slot, sid in node.items() if _s(sid)}
    old_days = {}
    for _, day in WEEKDAYS:
        names = sorted({slot_of.get(str(b.session_id), "unknown") for b in booked if (b.day or "").upper() == day})
        old_days[day] = "+".join(names) or "none"
    sessions = []
    for day, slot in slots.items():
        if slot is None:
            continue
        session_id = _s(node.get(slot))
        if not session_id:
            raise plan_update.PlanUpdateError("slot_not_in_catalogue", f"{label} has no {slot}")
        sessions.append(plan_update.SessionChoice(session_id, day))
    return label, sessions, old_days


def end_date_change(kind: str, deal: dict, flag: str, new_prop: str, current_prop: str, approval_prop: str,
                    extra_dates: tuple[str, ...] = (), child_id: str | None = None) -> ChangeSet:
    from . import extend

    change = ChangeSet(kind, approval=_s(deal.get(approval_prop)) or None)
    if not _yes(deal.get(flag)):
        return change
    change.status = "ok"
    new = _date_or_fail(change, deal, new_prop, "new_end_date")
    current = _date_or_fail(change, deal, current_prop, "current_end_date")
    for prop in extra_dates:
        if (value := _date_or_fail(change, deal, prop, prop)) is not None:
            change.data[prop] = value.isoformat()
    if new is None:
        return change if change.errors else change.fail("new_end_date_missing")
    change.data["new_end_date"] = new.isoformat()
    if change.errors:
        return change
    if current is None:
        change.notes.append("no_current_end_date")
        return change
    change.data["current_end_date"] = current.isoformat()
    if new == current:
        change.status = "no_change"
    else:
        change.notes.append("extended" if new > current else "shortened")
        if not child_id:
            return change.fail("no_famly_childid")
        funding_end = None
        if kind == extend.FUNDING:      # goes on the deal as the next reconfirmation due date (Drew 2026-12-16)
            funding_end = parse_date(deal.get("funding_reconfirmation_new_end_date"))
            if funding_end is None:
                return change.fail("new_funding_end_missing")
            if funding_end > new:
                return change.fail("funding_end_after_grace")
            old_end = _date_or_fail(change, deal, "funding_end_date", "current_funding_end")
            if change.errors:
                return change
            if new > current and old_end is not None and funding_end <= old_end:
                change.notes.append("funding_end_not_later")     # a stale date? The approver is warned
        change.request = extend.ExtendRequest(child_id, kind, current, new, funding_end)
    return change


def extension(kind: str, deal: dict, child_id: str | None) -> ChangeSet:
    """The funding reconfirmation or advanced fee extension on a deal, from its properties alone (no reads)."""
    if kind == "funding_reconfirmation":
        return end_date_change(kind, deal, "funding_reconfirmation_received",
                               "funding_reconfirmation_new_grace_period_end", "grace_period_end_date",
                               "funding_reconfirmation_approval",
                               extra_dates=("funding_reconfirmation_new_end_date",), child_id=child_id)
    return end_date_change(kind, deal, "advanced_fee_extension_requested", "advanced_fee_extension_new_end_date",
                           "advanced_fee_discount_end_date", "advanced_fee_extension_approval", child_id=child_id)


def leave_date(deal: dict, child_id: str | None, today: date) -> ChangeSet:
    """The deal's Leave Date and reasons, checked. Requested = a Leave Date on the deal; the Famly side (the
    child's current end date, the plans) is checked by leave.propose."""
    from . import leave

    change = ChangeSet("leave_date", approval=_s(deal.get("leave_date_approved")) or None)
    new = _date_or_fail(change, deal, "end_date", "leave_date")
    if new is None and not change.errors:
        return change
    change.status = "ok"
    if new is not None:
        change.data["leave_date"] = new.isoformat()
        if new < today:
            change.fail("leave_date_past")
    reasons = [r.strip() for r in _s(deal.get("leave_reasons")).split(";") if r.strip()]
    change.data["reasons"] = reasons
    if not child_id:
        change.fail("no_famly_childid")
    if change.errors:
        return change
    change.request = leave.LeaveRequest(child_id, new, leave.REASON_ID, reasons)
    return change


# --------------------------------------------------------------------------- one deal
KINDS = ("change_of_hours", "funding_reconfirmation", "advanced_fee_extension", "leave_date")


def check(deal: dict, stages: dict, *, plans_reader: Callable | None = None,
          catalogue: Callable[[], dict] | None = None, today: date | None = None) -> tuple[str | None, list[ChangeSet]]:
    """(deal error code or None, one ChangeSet per kind in KINDS) for a deal already read with PROPS."""
    from actions.onboard_dry_run.derive import norm_stage
    from actions.read_child_plans import runner as read_child_plans
    from integrations import session_catalogue

    plans_reader = plans_reader or (lambda child_id: read_child_plans.run(child_id, version=plan_update.PLAN_VERSION))
    catalogue = catalogue or session_catalogue._read
    today = today or date.today()
    pipeline = stages.get(_s(deal.get("dealstage")), ("", ""))[0]
    if norm_stage(pipeline) == ADHOC_PIPELINE:
        return "adhoc_deal", []
    child_id = _s(deal.get("famly_childid")) or None
    return None, [
        change_of_hours(deal, child_id, today, plans_reader, catalogue),
        extension("funding_reconfirmation", deal, child_id),
        extension("advanced_fee_extension", deal, child_id),
        leave_date(deal, child_id, today),
    ]


def read_deal(deal_id: str, hubspot, *, plans_reader: Callable | None = None,
              catalogue: Callable[[], dict] | None = None, today: date | None = None) -> dict:
    """Every change group on one deal, checked. Read-only (HubSpot deal + Famly plans)."""
    deal = hubspot.get_deal(deal_id, extra_properties=PROPS)
    out = {"deal_id": str(deal_id), "child_id": _s(deal.get("famly_childid")) or None}
    error, changes = check(deal, hubspot.stage_names(), plans_reader=plans_reader, catalogue=catalogue, today=today)
    if error:
        out["error"] = error
    else:
        out["changes"] = [c.as_dict() for c in changes]
    return out
