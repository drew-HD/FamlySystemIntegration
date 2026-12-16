"""Plan update: change an EXISTING child's plan from a date (days changed, funding changed or moved).

ENTRY POINT (change of hours builds on this):

    proposal = propose(UpdateRequest(child_id, effective_date, sessions=[...], funding=FundingChange(...)))
    approve(proposal.update_id, user)          # a person said yes (Slack button later; CLI now)
    outcome  = commit(proposal.update_id, confirm=True)

HOW AN UPDATE IS WRITTEN. Nothing is deleted. A NEW plan is created from the effective
date, copied from the plan in force on that date with only the asked-for changes. Famly ends the previous
plan where the new one starts (its `to` becomes the new plan's `from`; `to` is EXCLUSIVE), as
create_timeline relies on. The new plan's `to` is the old plan's `to`, or the start of the next existing
plan when there is one, so it never overlaps a later plan. Read back after the write checks both joins.

NEW DAYS AND LATER PLANS (change of hours, Drew 2026-12-07): every plan that starts AFTER the date gets the new
days too, edited in place (editor.set_plan_days; `request.later` maps the days through each plan's own sessions and
must name exactly those plans). When the date IS the start of a plan, that plan is edited in place and no plan is
created. Order at commit: the new plan (if any), then each later plan, each read back; the first failure stops the
rest (needs_attention with a code). Funding changes still touch one plan only.

HARD ERRORS (PlanUpdateError, nothing sent) for anything that could misprice a plan: no plan or two plans
in force on the date, the date before the plan's own start (or on it, for a funding change), a past date, new days
while a later plan exists and the request does not name exactly the later plans, more than one plan part, an unknown session id or day, a
missing funding method, funding hours outside 0-30. The old plan's rounding adjustments are NOT carried
(they were for the old totals): the approver is told.

WRITE GUARDS (PlanUpdateRefused, nothing sent): PLAN_UPDATE_MODE must be `live` (default off; `dry`
previews only), COMMIT_ENABLED true, confirm=True, the row approved and not expired (no allow-list: Drew,
2026-12-01), the date not passed, and the child's plans unchanged since
the preview (fingerprint). The row is claimed atomically before the write and never retried. The write
itself goes through plan_write.runner.commit (called, not changed), which previews again first.

Logs carry child and plan ids only.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable

from actions.plan_estimate.runner import (DOUBLED_NOTE, PreviewBuildError, build_preview_body, is_funded,
                                           products_on_funded, unsafe_to_send)
from actions.plan_write import runner as plan_runner
from actions.plan_write.builder import NEW_PLAN_ID, new_plan_part_id
from actions.read_child_plans import runner as read_child_plans

from . import editor, store

logger = logging.getLogger(__name__)

PLAN_VERSION = int(os.environ.get("INTAKE_PLAN_VERSION", "3"))
DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
MAX_FUNDED_HOURS = 30


class PlanUpdateError(ValueError):
    """The update cannot be built safely. Nothing was sent to Famly."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code


class PlanUpdateRefused(plan_runner.PlanCommitRefused):
    """A write guard blocked the commit. Nothing was sent to Famly."""


@dataclass
class SessionChoice:
    session_id: str
    day: str


@dataclass
class FundingChange:
    """Only the fields given are changed; the rest are kept from the plan in force."""

    hours: float | None = None
    minutes: float | None = None
    funding_type_ids: list[str] | None = None
    method: str | None = None


@dataclass
class LaterDays:
    """New days for one plan that starts after the change date (mapped through that plan's own sessions)."""
    plan_id: str
    sessions: list[SessionChoice]


@dataclass
class UpdateRequest:
    child_id: str
    effective_date: date
    sessions: list[SessionChoice] | None = None
    funding: FundingChange | None = None
    later: list[LaterDays] | None = None     # new days only: one entry for EVERY plan starting after the date


@dataclass
class Settings:
    mode: str = "off"
    commit_enabled: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        mode = (os.environ.get("PLAN_UPDATE_MODE") or "off").strip().lower()
        return cls(
            mode=mode if mode in ("off", "dry", "live") else "off",
            commit_enabled=(os.environ.get("COMMIT_ENABLED") or "").strip().lower() == "true",
        )


@dataclass
class Proposal:
    update_id: str
    child_id: str
    effective_date: str
    new_to: str | None
    old_plan_id: str
    old_estimate: Any
    new_estimate: Any
    body: dict
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    later: list[dict] = field(default_factory=list)   # [{planId, from, to, oldEstimate, newEstimate}]


@dataclass
class CommitOutcome:
    status: str
    new_plan_id: str | None = None
    detail: str | None = None


# --------------------------------------------------------------------------- dates and plan choice
def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _today(today) -> date:
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, str):
        return date.fromisoformat(today[:10])
    return today or date.today()


def select_plans(plans: list, effective: date):
    """(plan in force on `effective`, start of the first plan after it or None). `to` is exclusive."""
    covering, later = [], []
    for plan in plans:
        start, end = _day(plan.from_), _day(plan.to)
        if start is None:
            raise PlanUpdateError("plan_without_start", f"plan {plan.id} has no start date")
        if start <= effective and (end is None or effective < end):
            covering.append(plan)
        elif start > effective:
            later.append(start)
    if not covering:
        raise PlanUpdateError("no_plan_in_force", f"no plan covers {effective.isoformat()}")
    if len(covering) > 1:
        ids = ", ".join(sorted(str(p.id) for p in covering))
        raise PlanUpdateError("several_plans_in_force", f"{len(covering)} plans cover the date: {ids}")
    return covering[0], (min(later) if later else None)


def fingerprint(plans: list) -> str:
    """Changes whenever any plan of the child is added, removed, re-dated or re-versioned."""
    rows = sorted((str(p.id), str(p.version), str(p.from_), str(p.to)) for p in plans)
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


# --------------------------------------------------------------------------- the new plan's body
def _check_sessions(sessions: list[SessionChoice], known: set[str]) -> None:
    if not sessions:
        raise PlanUpdateError("no_sessions", "new days were asked for but the list is empty")
    if not known:
        raise PlanUpdateError("sessions_unchecked", "Famly returned no session list to check the ids against")
    seen = set()
    for choice in sessions:
        if choice.day not in DAYS:
            raise PlanUpdateError("bad_day", f"{choice.day!r} is not a day name")
        if not choice.session_id or choice.session_id not in known:
            raise PlanUpdateError("unknown_session", f"session {choice.session_id!r} is not offered to this child")
        key = (choice.session_id, choice.day)
        if key in seen:
            raise PlanUpdateError("duplicate_session", f"{choice.session_id} on {choice.day} is listed twice")
        seen.add(key)


def _apply_funding(old: dict | None, change: FundingChange) -> dict:
    settings = copy.deepcopy(old) if isinstance(old, dict) else {}
    method = change.method or settings.get("method")
    if not method:
        raise PlanUpdateError("funding_method_missing", "the plan has no funding method and none was given")
    settings["method"] = method
    if change.hours is not None:
        if isinstance(change.hours, bool) or not isinstance(change.hours, (int, float)) \
                or not 0 <= change.hours <= MAX_FUNDED_HOURS:
            raise PlanUpdateError("bad_funded_hours", f"funded hours must be 0 to {MAX_FUNDED_HOURS}")
        settings["hours"] = change.hours
        settings["minutes"] = change.minutes
    if change.funding_type_ids is not None:
        ids = change.funding_type_ids
        if not isinstance(ids, list) or not all(isinstance(i, str) and i.strip() for i in ids):
            raise PlanUpdateError("bad_funding_type_ids", "funding type ids must be non-empty strings")
        settings["fundingTypeIds"] = list(ids)
    settings.setdefault("fundingTypeIds", [])
    return settings


def build_update_body(plan, request: UpdateRequest, new_to: date | None, known_sessions: set[str]):
    """(body, notes): the new plan, copied from `plan` with only the asked-for changes."""
    if request.sessions is None and request.funding is None:
        raise PlanUpdateError("nothing_to_change", "give new sessions and/or a funding change")
    try:
        # Same field mapping as the screen's own body (plan_estimate); dates and ids replaced below.
        node = build_preview_body(plan, request.effective_date)["plan"]
    except PreviewBuildError as exc:
        raise PlanUpdateError("plan_incomplete", str(exc)) from exc
    parts = node["planParts"]
    if len(parts) != 1:
        raise PlanUpdateError("several_plan_parts", f"the plan has {len(parts)} parts; not handled")
    notes = []
    part = parts[0]
    part["planPartId"] = new_plan_part_id()
    if part.get("totalAdjustments"):
        notes.append("The old plan's rounding adjustments are not carried over; totals are Famly's own.")
        part["totalAdjustments"] = []
    if request.sessions is not None:
        _check_sessions(request.sessions, known_sessions)
        fundable = {b.get("sessionId"): b.get("fundable") for b in part["sessionBookings"]}
        part["sessionBookings"] = [
            {"sessionId": c.session_id, "fundable": fundable.get(c.session_id), "day": c.day,
             "start": None, "end": None} for c in request.sessions]
    if request.funding is not None:
        node["publicFundingSettings"] = _apply_funding(node.get("publicFundingSettings"), request.funding)
        if is_funded(node):
            part["productBookings"] = []
    node.update({"id": NEW_PLAN_ID, "from": request.effective_date.isoformat(),
                 "to": new_to.isoformat() if new_to else None,
                 "note": f"Plan update from {request.effective_date.isoformat()}"})
    return {"plan": node}, notes


# --------------------------------------------------------------------------- propose / approve / commit
def _require_mode(settings: Settings, *modes: str) -> None:
    if settings.mode not in modes:
        raise PlanUpdateRefused(f"PLAN_UPDATE_MODE is {settings.mode!r}; needs {' or '.join(modes)}")


def propose(request: UpdateRequest, *, settings: Settings | None = None, reader: Callable | None = None,
            client=None, today=None, version: int = PLAN_VERSION) -> Proposal:
    """Read the child's plans, build the new plan, have Famly preview it, store it. Never writes."""
    settings = settings or Settings.from_env()
    _require_mode(settings, "dry", "live")
    if not request.child_id:
        raise PlanUpdateError("no_child_id", "a child id is required")
    if request.effective_date < _today(today):
        raise PlanUpdateError("date_in_past", f"{request.effective_date.isoformat()} has passed")
    reader = reader or (lambda child_id: read_child_plans.run(child_id, version=version))
    result = reader(request.child_id)
    plan, next_start = select_plans(result.plans, request.effective_date)
    start = _day(plan.from_)
    new_days = request.sessions is not None
    in_place = new_days and request.effective_date == start   # the change date IS this plan's start
    if request.effective_date < start or (request.effective_date == start and not in_place):
        raise PlanUpdateError("date_not_after_plan_start",
                              f"plan {plan.id} starts {start.isoformat()}; the change must start later")
    if new_days and request.funding is not None and (next_start is not None or in_place):
        raise PlanUpdateError("several_plans_funding", "new days and a funding change together touch one plan only")
    known = {s.id for s in result.sessions if s.id}
    edits = _later_edits(result.plans, plan if in_place else None, request, known, _today(today))
    notes: list[str] = []
    warnings: list[str] = []
    new_to = None
    body: dict = {"plan": None, "childId": request.child_id}
    old_estimate = plan.monthly_estimate
    new_estimate = None
    if not in_place:
        ends = [d for d in (_day(plan.to), next_start) if d is not None]
        new_to = min(ends) if ends else None
        body, notes = build_update_body(plan, request, new_to, known)
        preview = plan_runner.preview(body, version, client=client)
        if preview.plan is None:
            raise PlanUpdateError("preview_empty", "Famly's preview returned no plan")
        if _day(preview.plan.from_) != request.effective_date or _day(preview.plan.to) != new_to:
            raise PlanUpdateError("preview_dates_differ", "Famly's preview moved the plan dates")
        new_estimate = preview.plan.monthly_estimate
        warnings = [f"{w.key}: {w.warning.title or w.warning.message or ''}" for w in preview.warnings]
    later = _preview_edits(edits, client)
    if any(products_on_funded(p.raw or {}) for p in [plan, *(target for target, _, _ in edits)]):
        warnings.append(DOUBLED_NOTE)
    if in_place:
        new_estimate = later[0]["newEstimate"]
    if later:
        body["laterEdits"] = later
        if any(e["adjustmentsDropped"] for e in later):
            notes.append("Rounding adjustments on the later plans are not carried over; totals are Famly's own.")

    update = store.Update(
        update_id=str(uuid.uuid4()), child_id=request.child_id,
        effective_date=request.effective_date.isoformat(), old_plan_id=str(plan.id),
        fingerprint=fingerprint(result.plans), body=body, status=store.PREVIEWED,
        created_at=datetime.now(timezone.utc).isoformat())
    store.save(update)
    logger.info("PLAN UPDATE PREVIEWED update_id=%s child_id=%s old_plan_id=%s from=%s later_plans=%d",
                update.update_id, update.child_id, plan.id, update.effective_date, len(later))
    return Proposal(update.update_id, request.child_id, update.effective_date,
                    new_to.isoformat() if new_to else None, str(plan.id), old_estimate, new_estimate, body,
                    warnings=warnings, notes=notes,
                    later=[{k: e[k] for k in ("planId", "from", "to", "oldEstimate", "newEstimate")} for e in later])


def _later_edits(plans: list, in_place_plan, request: UpdateRequest, known: set[str], today: date) -> list:
    """[(plan, body, adjustments_dropped)] for every plan that gets new days in place, earliest first: the plan
    that starts ON the change date (when `in_place_plan`) and every plan that starts after it. With new days, the
    request must name exactly the plans that start after the date (hard error otherwise)."""
    effective = request.effective_date
    after = sorted((p for p in plans if _day(p.from_) > effective), key=lambda p: _day(p.from_))
    if request.sessions is None:
        if request.later:
            raise PlanUpdateError("later_without_days", "later-plan days were given without new days")
        return []
    if after and request.later is None:
        raise PlanUpdateError("later_plan_keeps_old_days",
                              f"a later plan starts {_day(after[0].from_).isoformat()} and would keep the old days")
    given = {str(item.plan_id): item.sessions for item in request.later or []}
    if len(given) != len(request.later or []) or set(given) != {str(p.id) for p in after}:
        raise PlanUpdateError("later_plans_differ", "the later plans asked for are not the child's later plans")
    out = [(in_place_plan, request.sessions)] if in_place_plan is not None else []
    out += [(p, given[str(p.id)]) for p in after]
    edits = []
    for target, sessions in out:
        _check_sessions(sessions, known)
        try:
            editor.check_days(target, today, plans)
            body = editor.build_edit_body(target, sessions=[(c.session_id, c.day) for c in sessions])
        except editor.EditRefused as exc:
            raise PlanUpdateError("later_plan_refused", f"plan {target.id}: {exc}") from None
        dropped = any(part.get("totalAdjustments") for part in (target.raw or {}).get("planParts") or [])
        edits.append((target, body, dropped))
    return edits


def _preview_edits(edits: list, client) -> list[dict]:
    """Famly's preview of each new-days edit; the rows stored for the commit (ids, dates, bodies, estimates)."""
    if not edits:
        return []
    if client is None:
        from core.rest_client import RestClient
        client = RestClient()
    rest = editor.PlanEditRest(client)
    out = []
    for target, body, dropped in edits:
        try:
            node = editor.preview_days(rest, body)
        except editor.EditRefused as exc:
            raise PlanUpdateError("later_plan_preview", f"plan {target.id}: {exc}") from None
        out.append({"planId": str(target.id), "from": str(target.from_ or "")[:10],
                    "to": str(target.to or "")[:10] or None, "body": body,
                    "oldEstimate": target.monthly_estimate, "newEstimate": node.get("monthlyEstimate"),
                    "adjustmentsDropped": dropped})
    return out


def approve(update_id: str, user: str | None) -> bool:
    row = store.get(update_id)
    if row is None or row.is_expired:
        return False
    return store.move(update_id, store.PREVIEWED, store.APPROVED, approved_by=user or "unknown")


def reject(update_id: str, user: str | None) -> bool:
    return store.move(update_id, store.PREVIEWED, store.REJECTED, approved_by=user or "unknown")


def commit(update_id: str, *, confirm: bool, settings: Settings | None = None, reader: Callable | None = None,
           client=None, today=None, version: int = PLAN_VERSION) -> CommitOutcome:
    """Write an approved update. Every guard runs before anything is sent; never retried."""
    settings = settings or Settings.from_env()
    _require_mode(settings, "live")
    if not settings.commit_enabled:
        raise PlanUpdateRefused("COMMIT_ENABLED is not true")
    if confirm is not True:
        raise PlanUpdateRefused("confirm=True is required")
    row = store.get(update_id)
    if row is None:
        raise PlanUpdateRefused("no such update")
    if isinstance(row.body, dict) and row.body.get("kind"):
        raise PlanUpdateRefused("this row is not a new-plan update (a leave date change commits through leave.py)")
    if row.status != store.APPROVED:
        raise PlanUpdateRefused(f"the update is {row.status}, not approved")
    if row.is_expired:
        raise PlanUpdateRefused("the approval window has passed; preview again")
    create = row.body.get("plan") if isinstance(row.body, dict) else None
    later = (row.body.get("laterEdits") if isinstance(row.body, dict) else None) or []
    if create is None and not later:
        raise PlanUpdateRefused("the stored update has nothing to write")
    if create is not None and plan_runner.child_id_of(row.body) != row.child_id:
        raise PlanUpdateRefused("the stored body is for another child")
    if any(((e.get("body") or {}).get("plan") or {}).get("childId") != row.child_id for e in later):
        raise PlanUpdateRefused("a stored later-plan body is for another child")
    if any(unsafe_to_send(n) for n in [create, *((e.get("body") or {}).get("plan") for e in later)] if n):
        raise PlanUpdateRefused("a stored body books products on a funded plan; preview again")
    if any(_day(e.get("from")) is None or _day(e.get("from")) <= _today(today) for e in later):
        raise PlanUpdateRefused("a plan to give new days has started; preview again")
    effective = date.fromisoformat(row.effective_date)
    if effective < _today(today):
        raise PlanUpdateRefused("the effective date has passed; preview again")
    reader = reader or (lambda child_id: read_child_plans.run(child_id, version=version))
    if fingerprint(reader(row.child_id).plans) != row.fingerprint:
        raise PlanUpdateRefused("the child's plans changed since the preview; preview again")
    if not store.claim_for_commit(update_id):
        raise PlanUpdateRefused("another commit claimed this update")

    logger.info("PLAN UPDATE COMMITTING update_id=%s child_id=%s later_plans=%d", update_id, row.child_id,
                len(later))
    new_id = None
    problem = None
    if create is not None:
        try:
            result = plan_runner.commit({"plan": create}, version, confirm=True, allowed_child_ids={row.child_id},
                                        client=client)
        except Exception as exc:  # noqa: BLE001 - recorded, never retried
            store.move(update_id, store.COMMITTING, store.FAILED, detail=type(exc).__name__)
            logger.error("PLAN UPDATE FAILED update_id=%s child_id=%s error=%s",
                         update_id, row.child_id, type(exc).__name__)
            return CommitOutcome(store.FAILED, detail=type(exc).__name__)
        new_id = result.plan.id if result.plan else None
        after = reader(row.child_id).plans
        problem = read_back(after, row.old_plan_id, effective, create["to"])
        made = editor.plan_on_span(after, create["from"], create["to"])
        if problem is None and made is not None and products_on_funded(made.raw or {}):
            problem = "funded_products_booked"
    if problem is None and later:
        problem = _commit_later(later, client, reader, row.child_id, update_id)
    status = store.NEEDS_ATTENTION if problem else store.COMMITTED
    store.move(update_id, store.COMMITTING, status, detail=problem)
    logger.info("PLAN UPDATE %s update_id=%s child_id=%s new_plan_id=%s",
                status.upper(), update_id, row.child_id, new_id)
    return CommitOutcome(status, new_plan_id=new_id, detail=problem)


def _commit_later(later: list[dict], client, reader: Callable, child_id: str, update_id: str) -> str | None:
    """Save each approved later-plan body once (Famly previews it again first), in order, each read back. Returns
    None when all read back, else a code (messages.COMMIT_TEXT) and the rest are not sent. Never retried."""
    if client is None:
        from core.rest_client import RestClient
        client = RestClient()
    rest = editor.PlanEditRest(client)
    for item in later:
        plan_id = item["planId"]
        try:
            editor.set_plan_days(rest, item["body"], confirm=True)
        except Exception as exc:  # noqa: BLE001 - recorded, never retried
            logger.error("PLAN UPDATE LATER PLAN FAILED update_id=%s plan_id=%s error=%s", update_id, plan_id,
                         type(exc).__name__)
            return "later_plan_failed"
        try:
            plans = reader(child_id).plans
        except Exception as exc:  # noqa: BLE001
            logger.error("PLAN UPDATE LATER PLAN UNREADABLE update_id=%s plan_id=%s error=%s", update_id, plan_id,
                         type(exc).__name__)
            return "later_plan_unreadable"
        # Found by its dates: Famly gives the saved plan a new id.
        now = editor.plan_on_span(plans, item["from"], item["to"])
        if now is None or editor.booked_days(now.raw) != editor.booked_days(item["body"]["plan"]):
            logger.error("PLAN UPDATE LATER PLAN NOT SET update_id=%s plan_id=%s", update_id, plan_id)
            return "later_plan_not_set"
        if products_on_funded(now.raw):
            logger.error("PLAN UPDATE LATER PLAN PRODUCTS update_id=%s plan_id=%s", update_id, plan_id)
            return "funded_products_booked"
        logger.info("PLAN UPDATE LATER PLAN SET update_id=%s plan_id=%s now_plan_id=%s", update_id, plan_id, now.id)
    return None


def read_back(plans: list, old_plan_id: str, effective: date, new_to: str | None) -> str | None:
    """None when Famly holds what was meant: the old plan ends (exclusive) on the date and one new plan
    runs from it to `new_to`. Otherwise a short reason (ids and dates only)."""
    old = [p for p in plans if str(p.id) == old_plan_id]
    if not old:
        return "the old plan is gone"
    if _day(old[0].to) != effective:
        return f"the old plan ends {old[0].to}, not {effective.isoformat()}"
    new = [p for p in plans if _day(p.from_) == effective and str(p.id) != old_plan_id]
    if len(new) != 1:
        return f"{len(new)} plans start on {effective.isoformat()}"
    if _day(new[0].to) != _day(new_to):
        return f"the new plan ends {new[0].to}, not {new_to}"
    return None
