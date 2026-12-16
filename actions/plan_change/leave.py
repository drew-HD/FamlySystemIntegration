"""Leave date change (Drew 2026-12-07): the deal's approved Leave Date written to Famly.

    proposal = propose(LeaveRequest(...))      # reads Famly, previews the plan edit, stores a plan_update row
    (Slack Approve -> plan_update.approve(update_id))
    outcome  = commit(update_id, confirm=True)

THE WRITES, in this order, each settled by a read (never re-sent):
  1. the child's active dates: EditChildActiveDates (the onboarding join's document) with the start unchanged and
     endInfo {endDate = the leave date, reasonForLeavingId = Famly's "Other" (always, Drew 2026-12-07), additionalInfo
     = every ticked HubSpot Leave Reason}.
  2. every plan that starts after the leave date is deleted: editor.delete_plans_after (backup first, CanDeletePlan,
     one DELETE each, never retried).
  3. the plan in force on the leave date (or, when the leave date is after every plan, the last plan before it)
     gets `to` = leave date + 1 (Famly's `to` is exclusive): editor.set_plan_end, read back by its dates (Famly gives
     a saved plan a new id). Skipped when it already ends so.
DELETES BEFORE THE END (live, 2026-12-07): while the next plan exists Famly keeps a plan's end where that plan starts,
so the end can only be set once the later plans are gone. With plans to delete, the end is checked locally at the
preview (editor.check_end) and previewed by Famly just before its save, after the deletes.
The first step that does not read back stops the rest: the row goes to needs_attention with a code.

HARD ERRORS (LeaveError, nothing sent): the leave date is past or before the child's start, the child's start is
unknown, no plan starts on or before the leave date, several plans cover it, the plan to change has ended, a plan
to delete has started or lacks CanDeletePlan, Famly's preview moves other dates, nothing would change.
WRITE GUARDS (PlanUpdateRefused, nothing sent): as plan_update.commit: PLAN_UPDATE_MODE=live, COMMIT_ENABLED,
confirm=True, the row approved and not expired, the leave date not passed, the child's plans and start unchanged
since the preview, one atomic claim. Logs carry ids, dates and codes only.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from actions.onboard.join_writes import DATES_OP, DATES_QUERY, REASON_OTHER_ID
from actions.plan_estimate.runner import products_on_funded
from actions.plan_update import editor as edit
from actions.plan_update import runner as plan_update
from actions.plan_update import store

logger = logging.getLogger(__name__)

KIND = "leave_date"
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BACKUP_DIR = ROOT / "var" / "plan-backups"


class LeaveError(ValueError):
    """The leave date change cannot be made safely. Nothing was sent to Famly."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass
class LeaveRequest:
    child_id: str
    leave_date: date
    reason_id: str
    reasons: list[str]


@dataclass
class Proposal:
    update_id: str
    child_id: str
    leave_date: str
    current_end: str | None
    plan_id: str
    old_to: str | None
    new_to: str
    edit_needed: bool
    delete_ids: list[str]
    reasons: list[str]
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- reasons
# Every leave date is sent with Famly's "Other" reason; the HubSpot reasons go in the note (Drew 2026-12-07).
REASON_ID = REASON_OTHER_ID


def additional_info(reasons: list[str]) -> str:
    return ("Leave reasons: " + ", ".join(reasons)) if reasons else ""


# --------------------------------------------------------------------------- Famly reads
def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _summary(rest, child_id: str) -> tuple[date | None, date | None]:
    child = (rest.get(f"/v2/children/{child_id}/summary") or {}).get("child") or {}
    return _day(child.get("localStartDate")), _day(child.get("localEndDate") or child.get("endDate"))


def target_plan(plans: list, leave: date):
    """The plan whose end becomes leave + 1: the ONE plan covering the leave date, else the latest-starting plan
    before it (extended). `to` is exclusive."""
    starts = []
    for plan in plans:
        start = _day(plan.from_)
        if start is None:
            raise LeaveError("plan_without_start", str(plan.id))
        starts.append((start, plan))
    covering = [p for s, p in starts if s <= leave and (_day(p.to) is None or leave < _day(p.to))]
    if len(covering) > 1:
        raise LeaveError("several_plans_in_force")
    if covering:
        return covering[0]
    before = sorted(((s, p) for s, p in starts if s <= leave), key=lambda pair: pair[0])
    if not before:
        raise LeaveError("no_plan_before_leave_date")
    return before[-1][1]


def _defaults(settings, rest, reader, version):
    from actions.read_child_plans import runner as read_child_plans
    settings = settings or plan_update.Settings.from_env()
    if rest is None:
        from core.rest_client import RestClient
        rest = RestClient()
    reader = reader or (lambda child_id: read_child_plans.run(child_id, version=version, client=rest))
    return settings, rest, reader


# --------------------------------------------------------------------------- propose
def propose(request: LeaveRequest, *, settings=None, rest=None, reader: Callable | None = None, today=None,
            version: int = plan_update.PLAN_VERSION) -> Proposal:
    """Read the child's dates and plans, work out the edit and the deletes, have Famly preview the edit, store it.
    Never writes."""
    settings, rest, reader = _defaults(settings, rest, reader, version)
    if settings.mode not in ("dry", "live"):
        raise plan_update.PlanUpdateRefused(f"PLAN_UPDATE_MODE is {settings.mode!r}; needs dry or live")
    today = plan_update._today(today)
    leave = request.leave_date
    if leave < today:
        raise LeaveError("leave_date_past")
    try:
        start, current_end = _summary(rest, request.child_id)
    except Exception:  # noqa: BLE001 - REST error text can carry a body
        raise LeaveError("child_summary_unreadable") from None
    if start is None:
        raise LeaveError("child_start_unknown")
    if leave < start:
        raise LeaveError("leave_before_start")
    plans = reader(request.child_id).plans
    target = target_plan(plans, leave)
    new_to = leave + timedelta(days=1)
    edit_needed = _day(target.to) != new_to
    try:
        doomed = edit.check_delete(plans, leave, today)
        kept = [p for p in plans if p not in doomed]
        if edit_needed and doomed:
            # Famly cannot preview this end while the doomed plans exist (it keeps the end at the next plan's start):
            # local guards now, Famly's preview just before the save, after the deletes.
            edit.check_end(target, new_to, today, kept)
        elif edit_needed:
            edit.set_plan_end(edit.PlanEditRest(rest), target, new_to, today=today, confirm=False, plans=kept)
    except edit.EditRefused as exc:
        logger.info("LEAVE DATE refused child_id=%s plan_id=%s: %s", request.child_id, target.id, exc)
        raise LeaveError("plan_edit_refused", str(exc)) from None
    if current_end == leave and not edit_needed and not doomed:
        raise LeaveError("no_change")
    body = {"kind": KIND, "childId": request.child_id, "leaveDate": leave.isoformat(),
            "startDate": start.isoformat(), "currentEnd": current_end.isoformat() if current_end else None,
            "reasonId": request.reason_id, "additionalInfo": additional_info(request.reasons),
            "reasons": list(request.reasons), "planId": str(target.id),
            "oldTo": str(target.to or "")[:10] or None, "newTo": new_to.isoformat(), "editNeeded": edit_needed,
            "planFrom": str(target.from_ or "")[:10], "endPreviewed": bool(edit_needed and not doomed),
            "deleteIds": [str(p.id) for p in doomed]}
    row = store.Update(update_id=str(uuid.uuid4()), child_id=request.child_id, effective_date=leave.isoformat(),
                       old_plan_id=str(target.id), fingerprint=plan_update.fingerprint(plans), body=body,
                       status=store.PREVIEWED, created_at=datetime.now(timezone.utc).isoformat())
    store.save(row)
    logger.info("LEAVE DATE PREVIEWED update_id=%s child_id=%s plan_id=%s leave=%s deletes=%d", row.update_id,
                request.child_id, target.id, leave.isoformat(), len(doomed))
    notes = []
    if _day(target.to) is not None and new_to > _day(target.to):
        notes.append("extended")
    if edit_needed and products_on_funded(target.raw or {}):
        notes.append("products_removed")
    return Proposal(row.update_id, request.child_id, leave.isoformat(), body["currentEnd"], str(target.id),
                    body["oldTo"], body["newTo"], edit_needed, body["deleteIds"], list(request.reasons), notes)


# --------------------------------------------------------------------------- commit
def _finish(update_id: str, child_id: str, code: str | None) -> plan_update.CommitOutcome:
    status = store.NEEDS_ATTENTION if code else store.COMMITTED
    store.move(update_id, store.COMMITTING, status, detail=code)
    logger.info("LEAVE DATE %s update_id=%s child_id=%s code=%s", status.upper(), update_id, child_id, code or "-")
    return plan_update.CommitOutcome(status, detail=code)


def commit(update_id: str, *, confirm: bool, settings=None, rest=None, gql=None, reader: Callable | None = None,
           today=None, backup_dir=None, version: int = plan_update.PLAN_VERSION) -> plan_update.CommitOutcome:
    """Write an approved leave date change. Every guard runs before anything is sent; never retried."""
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
    if body.get("kind") != KIND or body.get("childId") != row.child_id:
        raise refused("the stored row is not a leave date change for this child")
    if row.status != store.APPROVED:
        raise refused(f"the update is {row.status}, not approved")
    if row.is_expired:
        raise refused("the approval window has passed; preview again")
    today = plan_update._today(today)
    leave = date.fromisoformat(body["leaveDate"])
    if leave < today:
        raise refused("the leave date has passed; preview again")
    child_id = row.child_id
    plans = reader(child_id).plans
    if plan_update.fingerprint(plans) != row.fingerprint:
        raise refused("the child's plans changed since the preview; preview again")
    try:
        start, _ = _summary(rest, child_id)
    except Exception:  # noqa: BLE001
        raise refused("the child's dates could not be read") from None
    if start is None or start.isoformat() != body["startDate"]:
        raise refused("the child's start date changed since the preview; preview again")
    # Every plan guard runs again HERE, before the claim and the first write, so a plan that ended or lost
    # CanDeletePlan since the preview never leaves the leave date written with the plan steps refused.
    doomed_ids = set(body.get("deleteIds") or [])
    new_to = date.fromisoformat(body["newTo"])
    try:
        if {str(p.id) for p in edit.check_delete(plans, leave, today)} != doomed_ids:
            raise refused("the plans after the leave date changed since the preview; preview again")
        if body.get("editNeeded"):
            target = next((p for p in plans if str(p.id) == body["planId"]), None)
            if target is None:
                raise refused("the plan to change is gone; preview again")
            edit.check_end(target, new_to, today, [p for p in plans if str(p.id) not in doomed_ids])
    except edit.EditRefused as exc:
        raise refused(f"a plan guard failed since the preview ({exc}); preview again") from None
    if not store.claim_for_commit(update_id):
        raise refused("another commit claimed this update")
    if gql is None:
        from core.client import GraphQLClient
        gql = GraphQLClient()

    # 1. active dates (start unchanged, the leave date and reason), settled by reading the summary
    logger.info("LEAVE DATE COMMITTING update_id=%s child_id=%s", update_id, child_id)
    end_info = {"endDate": body["leaveDate"], "reasonForLeavingId": body["reasonId"],
                "additionalInfo": body["additionalInfo"]}
    try:
        gql.execute(query_path=DATES_QUERY, operation_name=DATES_OP,
                    variables={"childId": child_id, "isParent": False,
                               "childActiveDates": {"startDate": body["startDate"], "endInfo": end_info}})
    except Exception as exc:  # noqa: BLE001 - settled by the read below, never re-sent
        logger.warning("LEAVE DATE active dates update_id=%s sent with error %s", update_id, type(exc).__name__)
    try:
        start_now, end_now = _summary(rest, child_id)
    except Exception:  # noqa: BLE001
        return _finish(update_id, child_id, "active_dates_unreadable")
    if start_now is None or start_now.isoformat() != body["startDate"] or end_now != leave:
        return _finish(update_id, child_id, "active_dates_not_set")

    # 2. the plans after the leave date, deleted (latest first, each backed up first). BEFORE the end: Famly keeps a
    # plan's end at the next plan's start while that plan exists.
    if doomed_ids:
        try:
            doomed = edit.check_delete(plans, leave, today)
            if {str(p.id) for p in doomed} != doomed_ids:
                return _finish(update_id, child_id, "plans_to_delete_changed")
            edit.delete_plans_after(edit.PlanDeleteRest(rest), plans, leave, today=today, confirm=True,
                                    backup_dir=backup_dir or DEFAULT_BACKUP_DIR)
        except Exception as exc:  # noqa: BLE001 - recorded, never retried
            logger.error("LEAVE DATE delete update_id=%s failed: %s", update_id, type(exc).__name__)
            return _finish(update_id, child_id, "plan_delete_failed")
        try:
            left = {str(p.id) for p in reader(child_id).plans}
        except Exception:  # noqa: BLE001
            return _finish(update_id, child_id, "plan_delete_unreadable")
        if left & doomed_ids:
            return _finish(update_id, child_id, "plan_delete_not_done")

    # 3. the plan's end (to = leave + 1, exclusive), on the plans as they are now; Famly previews it, then one save.
    # Also checked whenever plans were deleted, even if the end looked right at the preview: Famly may move the end
    # once the next plan is gone.
    if body.get("editNeeded") or doomed_ids:
        try:
            plans = reader(child_id).plans
        except Exception:  # noqa: BLE001
            return _finish(update_id, child_id, "plan_end_read_failed")
        target = next((p for p in plans if str(p.id) == body["planId"]), None)
        if target is None and body.get("planFrom"):          # its id may have changed: the one plan on its start,
            allowed = {body.get("oldTo"), None, new_to.isoformat()}          # still ending where it did (or open)
            same_start = [p for p in plans if str(p.from_ or "")[:10] == body["planFrom"]]
            if len(same_start) == 1 and (str(same_start[0].to or "")[:10] or None) in allowed:
                target = same_start[0]
        if target is None:
            return _finish(update_id, child_id, "plan_end_target_gone")
        if _day(target.to) != new_to:
            try:
                edit.set_plan_end(edit.PlanEditRest(rest), target, new_to, today=today, confirm=True, plans=plans)
            except Exception as exc:  # noqa: BLE001 - recorded, never retried
                logger.error("LEAVE DATE plan end update_id=%s failed: %s", update_id, type(exc).__name__)
                return _finish(update_id, child_id, "plan_end_failed")
            try:
                plans = reader(child_id).plans
            except Exception:  # noqa: BLE001
                return _finish(update_id, child_id, "plan_end_unreadable")
            # Found by its dates, not its id: Famly gives the saved plan a new id.
            if edit.plan_on_span(plans, target.from_, new_to) is None:
                return _finish(update_id, child_id, "plan_end_not_set")
    return _finish(update_id, child_id, None)
