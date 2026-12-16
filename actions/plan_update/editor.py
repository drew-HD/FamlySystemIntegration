"""Edit an EXISTING plan in place: Famly's own save, `PUT /v2/plans/{id}?version=3`, the same call its
plan editor sends (Drew's capture, 2026-12-01; the preview is the same call with `preview=true`).

LEAVE DATES (Drew 2026-12-07): `set_plan_end` changes the `to` of the plan in force or a future plan (never a plan
that has ended), and `delete_plans_after` deletes the plans that start after a new leave date (`DELETE
/v2/plans/{id}`, the call delete_plans proved; each plan backed up to var/plan-backups first, CanDeletePlan
required, one request each, never retried). Only the leave date change (actions/plan_change/leave.py) uses them.

FAMLY GIVES A SAVED PLAN A NEW ID (live, 2026-12-07): the old id is gone after a save, so every read-back finds
the edited plan by its dates (`plan_on_span`), never by the id it had.

CHANGE OF HOURS (Drew 2026-12-07): `set_plan_days` gives a FUTURE plan new weekly days (one plan part only; the
part's rounding adjustments are dropped), previewed with the same body first; plan_update.runner uses it for every
plan that starts on or after a change of hours date.

FUNDING / ADVANCED FEE END DATES (Drew 2026-12-16): only actions/plan_change/extend.py passes `started_ok=True`
(`ended_ok` for an end), which lets it move or delete the plan AFTER the old end date even when that plan has
started, and extend the plan that ended there. It does so only when nothing on the next plan has been invoiced.

The first edit was moving a future plan's START (`from`). Famly then moves the previous plan's `to`
itself (Drew, 2026-12-01), so extending or shortening the plan before it needs no other write and nothing is
ever deleted.

GUARDS (EditRefused, nothing sent): confirm=True; the plan starts AFTER today (never the plan in force or a
past plan); the new start is after today, differs from the current one and is before the plan's own `to`
(exclusive); the body's plan id is the plan in the path. Every save is previewed first with the same body,
and a preview that comes back with other dates stops it. One save per call, never retried. Logs carry ids
and dates only. Callers add their own gates (PLAN_UPDATE_MODE=live, COMMIT_ENABLED, approval) on top.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from typing import Any

from actions.plan_estimate.runner import is_funded, part_body, products_on_funded

logger = logging.getLogger(__name__)

PLANS_PATH = "/v2/plans"
EDIT_VERSION = "3"
_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")


class EditRefused(ValueError):
    """A guard failed or the plan cannot be mapped. Nothing was saved."""


def _as_date(value: Any) -> date | None:
    text = str(value or "")[:10]
    return date.fromisoformat(text) if text else None


def build_edit_body(plan, *, new_from: date | None = None, new_to: date | None = None,
                    sessions: list | None = None) -> dict:
    """`{"plan": {...}}` for saving `plan` (as the list call returned it, `plan.raw`) with only `from` and/or `to`
    (exclusive) changed, or with `sessions` ([(session_id, day)]) as the one plan part's new weekly bookings
    (`fundable` kept per session as read; the part's rounding adjustments dropped, they were for the old totals).
    A funded plan is sent without products (Famly adds its own). Every other field is copied as read; nothing is guessed (a missing id raises)."""
    raw = plan.raw if isinstance(getattr(plan, "raw", None), dict) else {}
    for key in ("id", "childId"):
        if not raw.get(key):
            raise EditRefused(f"the plan has no {key}")
    parts = raw.get("planParts")
    if not isinstance(parts, list) or not parts:
        raise EditRefused("the plan has no plan parts")
    try:
        mapped = [part_body(p, funded=is_funded(raw)) for p in parts if isinstance(p, dict)]
    except ValueError as exc:
        raise EditRefused(str(exc)) from None
    if sessions is not None:
        if len(mapped) != 1:
            raise EditRefused(f"the plan has {len(mapped)} plan parts; new days need exactly one")
        if not sessions:
            raise EditRefused("the new days list is empty")
        part = mapped[0]
        fundable = {b.get("sessionId"): b.get("fundable") for b in part["sessionBookings"]}
        part["sessionBookings"] = [{"sessionId": sid, "fundable": fundable.get(sid), "day": day,
                                    "start": None, "end": None} for sid, day in sessions]
        part["totalAdjustments"] = []
    body = {
        "id": raw["id"],
        "childId": raw["childId"],
        "pricingGroupId": raw.get("pricingGroupId"),
        "ruleGroupId": raw.get("ruleGroupId"),
        "note": raw.get("note"),
        "from": (new_from.isoformat() if new_from else str(raw.get("from") or "")[:10]),
        "to": (new_to.isoformat() if new_to else raw.get("to")),
        "planParts": mapped,
    }
    settings = raw.get("publicFundingSettings")
    if isinstance(settings, dict):
        keep = {k: settings[k] for k in ("method", "hours", "minutes", "fundingTypeIds", "maxFundedMinutes")
                if k in settings}
        if settings.get("grantIds"):
            keep["grantIds"] = settings["grantIds"]
        body["publicFundingSettings"] = keep
    return {"plan": body}


class PlanEditRest:
    """The only path that SAVES an existing plan (a PUT without preview). Counts its saves."""

    def __init__(self, client):
        self._client = client
        self.saves = 0

    def _check(self, plan_id: str, body: dict) -> None:
        if not isinstance(plan_id, str) or not _ID.match(plan_id):
            raise EditRefused("plan id is not a plain id")
        plan = body.get("plan") if isinstance(body, dict) else None
        if not isinstance(plan, dict) or plan.get("id") != plan_id:
            raise EditRefused("the body's plan id is not the plan being saved")

    def preview(self, plan_id: str, body: dict) -> Any:
        self._check(plan_id, body)
        return self._client.request("PUT", f"{PLANS_PATH}/{plan_id}",
                                    params={"preview": "true", "version": EDIT_VERSION}, json_body=body)

    def save(self, plan_id: str, body: dict) -> Any:
        self._check(plan_id, body)
        self.saves += 1
        return self._client.request("PUT", f"{PLANS_PATH}/{plan_id}",
                                    params={"version": EDIT_VERSION}, json_body=body)


def check_move(plan, new_from: date, today: date, plans: list, *, started_ok: bool = False) -> None:
    """The guards for moving `plan`'s start to `new_from`, given ALL the child's plans. Raises EditRefused.
    The previous plan must still start before the new start: a move onto or past it would swallow that plan,
    which is a delete in effect."""
    start = _as_date(getattr(plan, "from_", None) or (plan.raw or {}).get("from"))
    end = _as_date(getattr(plan, "to", None) or (plan.raw or {}).get("to"))
    if start is None:
        raise EditRefused("the plan has no start date")
    if start <= today and not started_ok:
        raise EditRefused("only a plan that starts after today can be edited (this one is in force or past)")
    if new_from <= today:
        raise EditRefused("the new start must be after today")
    if new_from == start:
        raise EditRefused("the new start is the plan's current start")
    if end is not None and new_from >= end:
        raise EditRefused("the new start must be before the plan's own end (to is exclusive)")
    plan_id = getattr(plan, "id", None)
    if not any(getattr(p, "id", None) == plan_id for p in plans):
        raise EditRefused("the plan is not one of the child's plans")
    if any(_as_date(getattr(p, "from_", None)) is None for p in plans):
        raise EditRefused("one of the child's plans has no start date; not guessing")
    earlier = [s for p in plans if getattr(p, "id", None) != plan_id
               and (s := _as_date(getattr(p, "from_", None))) is not None and s < start]
    if earlier and max(earlier) >= new_from:
        raise EditRefused("the new start is on or before the previous plan's start (it would swallow that plan)")


def _check_products(node: dict) -> None:
    """Famly's preview of a funded plan must have no booked products (they would be charged twice)."""
    if products_on_funded(node):
        raise EditRefused("the preview books products on a funded plan")


def move_plan_start(editor: PlanEditRest, plan, new_from: date, *, today: date, confirm: bool,
                    plans: list, started_ok: bool = False) -> dict:
    """Move a future plan's start. `plans`: ALL the child's plans, read just before. Previews, then saves once.
    Returns {"previewFrom", "previewTo", "saved"}. Without confirm=True only the preview is sent. Callers other
    than the test-child probe must also gate on PLAN_UPDATE_MODE=live, COMMIT_ENABLED and an approval."""
    check_move(plan, new_from, today, plans, started_ok=started_ok)
    body = build_edit_body(plan, new_from=new_from)
    plan_id = body["plan"]["id"]
    preview = editor.preview(plan_id, body)
    node = (preview or {}).get("plan") if isinstance(preview, dict) else None
    p_from = str((node or {}).get("from") or "")[:10]
    p_to = str((node or {}).get("to") or "")[:10] or None
    want_to = str(body["plan"]["to"] or "")[:10] or None
    if p_from != new_from.isoformat() or p_to != want_to:
        raise EditRefused(f"the preview came back with other dates ({p_from}..{p_to or 'open'})")
    _check_products(node)
    out = {"previewFrom": p_from, "previewTo": p_to, "saved": False}
    if confirm is not True:
        return out
    logger.info("PLAN EDIT saving plan_id=%s new_from=%s", plan_id, new_from.isoformat())
    editor.save(plan_id, body)
    out["saved"] = True
    return out


# --------------------------------------------------------------------------- change of hours: new days
def booked_days(plan_node: dict) -> set[tuple[str, str]]:
    """{(session_id, day)} booked in a plan's parts (a raw plan node, as listed or as previewed)."""
    return {(b.get("sessionId"), b.get("day")) for part in (plan_node or {}).get("planParts") or []
            for b in part.get("sessionBookings") or []}


def plan_on_span(plans: list, start, end) -> Any:
    """The one plan running from `start` to `end` (exclusive; None = open), else None. A SAVED edit is found this
    way, never by its id: Famly gives a plan a new id when its save is accepted (live, 2026-12-07)."""
    want = (str(start or "")[:10], str(end or "")[:10] or None)
    found = [p for p in plans if (str(p.from_ or "")[:10], str(p.to or "")[:10] or None) == want]
    return found[0] if len(found) == 1 else None


def check_days(plan, today: date, plans: list) -> None:
    """Guards for giving `plan` new days: it is one of the child's plans and starts AFTER today (never the plan in
    force or a past plan). Raises EditRefused."""
    start = _as_date(getattr(plan, "from_", None) or (plan.raw or {}).get("from"))
    if start is None:
        raise EditRefused("the plan has no start date")
    if start <= today:
        raise EditRefused("only a plan that starts after today can be given new days")
    if not any(getattr(p, "id", None) == getattr(plan, "id", None) for p in plans):
        raise EditRefused("the plan is not one of the child's plans")


def preview_days(editor: PlanEditRest, body: dict) -> dict:
    """Famly's preview of a new-days body; the previewed plan node. Raises EditRefused when the preview moves the
    plan's dates or books other days than asked."""
    plan = body["plan"]
    preview = editor.preview(plan["id"], body)
    node = (preview or {}).get("plan") if isinstance(preview, dict) else None
    if not isinstance(node, dict):
        raise EditRefused("Famly's preview returned no plan")
    p_from, p_to = str(node.get("from") or "")[:10], str(node.get("to") or "")[:10] or None
    if p_from != str(plan["from"])[:10] or p_to != (str(plan["to"] or "")[:10] or None):
        raise EditRefused(f"the preview came back with other dates ({p_from}..{p_to or 'open'})")
    if booked_days(node) != booked_days(plan):
        raise EditRefused("the preview books other days than asked")
    _check_products(node)
    return node


def set_plan_days(editor: PlanEditRest, body: dict, *, confirm: bool) -> dict:
    """Save a stored new-days body (built by build_edit_body(sessions=...) and approved): previews it again with
    the same body, then saves once with confirm=True; never retried. Returns the previewed plan node. Callers gate
    on PLAN_UPDATE_MODE=live, COMMIT_ENABLED and an approval, and read back."""
    node = preview_days(editor, body)
    if confirm is not True:
        return node
    logger.info("PLAN EDIT saving plan_id=%s new days", body["plan"]["id"])
    editor.save(body["plan"]["id"], body)
    return node


# --------------------------------------------------------------------------- leave dates: end and delete
def check_end(plan, new_to: date, today: date, plans: list, *, ended_ok: bool = False) -> None:
    """Guards for setting `plan`'s `to` (EXCLUSIVE) to `new_to`, given ALL the child's plans. Raises EditRefused.
    The plan may be in force or in the future, never ended; the new last covered day (new_to - 1) is today or
    later; no other plan may start inside the new span (the leave date change deletes the later plans BEFORE this
    edit and passes the remaining plans)."""
    start = _as_date(getattr(plan, "from_", None) or (plan.raw or {}).get("from"))
    end = _as_date(getattr(plan, "to", None) or (plan.raw or {}).get("to"))
    if start is None:
        raise EditRefused("the plan has no start date")
    if end is not None and end <= today and not ended_ok:
        raise EditRefused("the plan has ended; a past plan is never edited")
    if new_to <= today:
        raise EditRefused("the new end must leave today or later covered (to is exclusive)")
    if new_to <= start:
        raise EditRefused("the new end must be after the plan's start")
    if end == new_to:
        raise EditRefused("the new end is the plan's current end")
    plan_id = getattr(plan, "id", None)
    if not any(getattr(p, "id", None) == plan_id for p in plans):
        raise EditRefused("the plan is not one of the child's plans")
    for other in plans:
        if getattr(other, "id", None) == plan_id:
            continue
        other_start = _as_date(getattr(other, "from_", None))
        if other_start is None:
            raise EditRefused("one of the child's plans has no start date; not guessing")
        if start < other_start < new_to:
            raise EditRefused("another plan starts inside the new span; it would overlap")


def set_plan_end(editor: PlanEditRest, plan, new_to: date, *, today: date, confirm: bool, plans: list,
                 ended_ok: bool = False) -> dict:
    """Set the `to` (exclusive) of the plan in force or a future plan. Previews, then saves once with confirm=True.
    Returns {"previewFrom", "previewTo", "saved"}. Callers gate on PLAN_UPDATE_MODE=live, COMMIT_ENABLED and an
    approval."""
    check_end(plan, new_to, today, plans, ended_ok=ended_ok)
    body = build_edit_body(plan, new_to=new_to)
    plan_id = body["plan"]["id"]
    preview = editor.preview(plan_id, body)
    node = (preview or {}).get("plan") if isinstance(preview, dict) else None
    p_from = str((node or {}).get("from") or "")[:10]
    p_to = str((node or {}).get("to") or "")[:10] or None
    if p_from != str(body["plan"]["from"])[:10] or p_to != new_to.isoformat():
        raise EditRefused(f"the preview came back with other dates ({p_from}..{p_to or 'open'})")
    _check_products(node)
    out = {"previewFrom": p_from, "previewTo": p_to, "saved": False}
    if confirm is not True:
        return out
    logger.info("PLAN EDIT saving plan_id=%s new_to=%s", plan_id, new_to.isoformat())
    editor.save(plan_id, body)
    out["saved"] = True
    return out


CAN_DELETE = "CanDeletePlan"


class PlanDeleteRest:
    """The only path here that DELETES a plan: one `DELETE /v2/plans/{id}` per call, no body. Counts its deletes."""

    def __init__(self, client):
        self._client = client
        self.deletes = 0

    def delete(self, plan_id: str) -> Any:
        if not isinstance(plan_id, str) or not _ID.match(plan_id):
            raise EditRefused("plan id is not a plain id")
        self.deletes += 1
        return self._client.request("DELETE", f"{PLANS_PATH}/{plan_id}")


def plans_after(plans: list, last_day: date) -> list:
    """The plans that start after `last_day` (the leave date), earliest first. A plan with no start raises."""
    out = []
    for plan in plans:
        start = _as_date(getattr(plan, "from_", None))
        if start is None:
            raise EditRefused("one of the child's plans has no start date; not guessing")
        if start > last_day:
            out.append((start, plan))
    return [p for _, p in sorted(out, key=lambda pair: pair[0])]


def check_delete(plans: list, last_day: date, today: date, *, started_ok: bool = False) -> list:
    """The plans to delete after `last_day`, checked: each starts after today (unless `started_ok`) and carries
    CanDeletePlan."""
    doomed = plans_after(plans, last_day)
    for plan in doomed:
        if _as_date(plan.from_) <= today and not started_ok:
            raise EditRefused("a plan to delete has already started")
        if CAN_DELETE not in (getattr(plan, "behaviors", None) or []):
            raise EditRefused(f"plan {plan.id} cannot be deleted (no {CAN_DELETE})")
    return doomed


def delete_plans_after(deleter: PlanDeleteRest, plans: list, last_day: date, *, today: date, confirm: bool,
                       backup_dir, started_ok: bool = False) -> list[str]:
    """Delete every plan that starts after `last_day`, latest first. Each plan's full JSON is written to
    `backup_dir/<child>/<plan>.json` BEFORE its delete (no backup, no delete). One request per plan, never
    retried; an error stops the rest and is raised. Returns the ids sent. The caller reads back."""
    from json import dumps
    from pathlib import Path

    doomed = check_delete(plans, last_day, today, started_ok=started_ok)
    if confirm is not True:
        return []
    sent = []
    for plan in reversed(doomed):
        folder = Path(backup_dir) / str(plan.child_id or (plan.raw or {}).get("childId") or "unknown")
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{plan.id}.json"
        target.write_text(dumps(plan.raw or {}, indent=2, sort_keys=True), encoding="utf-8")
        if not target.exists():
            raise EditRefused("the backup was not written; not deleting")
        logger.info("PLAN DELETE plan_id=%s", plan.id)
        deleter.delete(str(plan.id))
        sent.append(str(plan.id))
    return sent
