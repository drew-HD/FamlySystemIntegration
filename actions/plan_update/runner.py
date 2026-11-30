"""Plan update: change an EXISTING child's plan from a date (days changed, funding changed or moved).

ENTRY POINT (change of hours builds on this):

    proposal = propose(UpdateRequest(child_id, effective_date, sessions=[...], funding=FundingChange(...)))
    approve(proposal.update_id, user)          # a person said yes (Slack button later; CLI now)
    outcome  = commit(proposal.update_id, confirm=True)

HOW AN UPDATE IS WRITTEN. Nothing existing is edited or deleted. A NEW plan is created from the effective
date, copied from the plan in force on that date with only the asked-for changes. Famly ends the previous
plan where the new one starts (its `to` becomes the new plan's `from`; `to` is EXCLUSIVE), as
create_timeline relies on. The new plan's `to` is the old plan's `to`, or the start of the next existing
plan when there is one, so it never overlaps a later plan. Read back after the write checks both joins.

HARD ERRORS (PlanUpdateError, nothing sent) for anything that could misprice a plan: no plan or two plans
in force on the date, the date on or before the plan's own start, a past date, new days while a later plan
exists (that plan would keep the old days), more than one plan part, an unknown session id or day, a
missing funding method, funding hours outside 0-30. The old plan's rounding adjustments are NOT carried
(they were for the old totals): the approver is told.

WRITE GUARDS (PlanUpdateRefused, nothing sent): PLAN_UPDATE_MODE must be `live` (default off; `dry`
previews only), COMMIT_ENABLED true, confirm=True, the row approved and not expired, the child listed in
PLAN_UPDATE_ALLOWED_CHILD_IDS (no wildcard), the date not passed, and the child's plans unchanged since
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

from actions.plan_estimate.runner import PreviewBuildError, build_preview_body
from actions.plan_write import runner as plan_runner
from actions.plan_write.builder import NEW_PLAN_ID, new_plan_part_id
from actions.read_child_plans import runner as read_child_plans

from . import store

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
class UpdateRequest:
    child_id: str
    effective_date: date
    sessions: list[SessionChoice] | None = None
    funding: FundingChange | None = None


@dataclass
class Settings:
    mode: str = "off"
    commit_enabled: bool = False
    allowed_child_ids: frozenset = frozenset()

    @classmethod
    def from_env(cls) -> "Settings":
        mode = (os.environ.get("PLAN_UPDATE_MODE") or "off").strip().lower()
        ids = os.environ.get("PLAN_UPDATE_ALLOWED_CHILD_IDS") or ""
        return cls(
            mode=mode if mode in ("off", "dry", "live") else "off",
            commit_enabled=(os.environ.get("COMMIT_ENABLED") or "").strip().lower() == "true",
            allowed_child_ids=frozenset(i.strip() for i in ids.split(",") if i.strip() and i.strip() != "*"),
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
    if request.effective_date <= start:
        raise PlanUpdateError("date_not_after_plan_start",
                              f"plan {plan.id} starts {start.isoformat()}; the change must start later")
    if request.sessions is not None and next_start is not None:
        raise PlanUpdateError("later_plan_keeps_old_days",
                              f"a later plan starts {next_start.isoformat()} and would keep the old days")
    ends = [d for d in (_day(plan.to), next_start) if d is not None]
    new_to = min(ends) if ends else None
    known = {s.id for s in result.sessions if s.id}
    body, notes = build_update_body(plan, request, new_to, known)

    preview = plan_runner.preview(body, version, client=client)
    if preview.plan is None:
        raise PlanUpdateError("preview_empty", "Famly's preview returned no plan")
    if _day(preview.plan.from_) != request.effective_date or _day(preview.plan.to) != new_to:
        raise PlanUpdateError("preview_dates_differ", "Famly's preview moved the plan dates")

    update = store.Update(
        update_id=str(uuid.uuid4()), child_id=request.child_id,
        effective_date=request.effective_date.isoformat(), old_plan_id=str(plan.id),
        fingerprint=fingerprint(result.plans), body=body, status=store.PREVIEWED,
        created_at=datetime.now(timezone.utc).isoformat())
    store.save(update)
    logger.info("PLAN UPDATE PREVIEWED update_id=%s child_id=%s old_plan_id=%s from=%s",
                update.update_id, update.child_id, plan.id, update.effective_date)
    return Proposal(update.update_id, request.child_id, update.effective_date,
                    new_to.isoformat() if new_to else None, str(plan.id), plan.monthly_estimate,
                    preview.plan.monthly_estimate, body,
                    warnings=[f"{w.key}: {w.warning.title or w.warning.message or ''}" for w in preview.warnings], notes=notes)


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
    if row.status != store.APPROVED:
        raise PlanUpdateRefused(f"the update is {row.status}, not approved")
    if row.is_expired:
        raise PlanUpdateRefused("the approval window has passed; preview again")
    if row.child_id not in settings.allowed_child_ids:
        raise PlanUpdateRefused(f"child {row.child_id} is not in PLAN_UPDATE_ALLOWED_CHILD_IDS")
    if plan_runner.child_id_of(row.body) != row.child_id:
        raise PlanUpdateRefused("the stored body is for another child")
    effective = date.fromisoformat(row.effective_date)
    if effective < _today(today):
        raise PlanUpdateRefused("the effective date has passed; preview again")
    reader = reader or (lambda child_id: read_child_plans.run(child_id, version=version))
    if fingerprint(reader(row.child_id).plans) != row.fingerprint:
        raise PlanUpdateRefused("the child's plans changed since the preview; preview again")
    if not store.claim_for_commit(update_id):
        raise PlanUpdateRefused("another commit claimed this update")

    logger.info("PLAN UPDATE COMMITTING update_id=%s child_id=%s", update_id, row.child_id)
    try:
        result = plan_runner.commit(row.body, version, confirm=True, allowed_child_ids={row.child_id},
                                    client=client)
    except Exception as exc:  # noqa: BLE001 - recorded, never retried
        store.move(update_id, store.COMMITTING, store.FAILED, detail=type(exc).__name__)
        logger.error("PLAN UPDATE FAILED update_id=%s child_id=%s error=%s",
                     update_id, row.child_id, type(exc).__name__)
        return CommitOutcome(store.FAILED, detail=type(exc).__name__)
    new_id = result.plan.id if result.plan else None
    problem = read_back(reader(row.child_id).plans, row.old_plan_id, effective, row.body["plan"]["to"])
    status = store.NEEDS_ATTENTION if problem else store.COMMITTED
    store.move(update_id, store.COMMITTING, status, detail=problem)
    logger.info("PLAN UPDATE %s update_id=%s child_id=%s new_plan_id=%s",
                status.upper(), update_id, row.child_id, new_id)
    return CommitOutcome(status, new_plan_id=new_id, detail=problem)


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
