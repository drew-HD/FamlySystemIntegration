"""Edit an EXISTING FUTURE plan in place: Famly's own save, `PUT /v2/plans/{id}?version=3`, the same call its
plan editor sends (Drew's capture, 2026-12-01; the preview is the same call with `preview=true`).

The one edit used so far is moving a future plan's START (`from`). Famly then moves the previous plan's `to`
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

from actions.plan_estimate.runner import part_body

logger = logging.getLogger(__name__)

PLANS_PATH = "/v2/plans"
EDIT_VERSION = "3"
_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")


class EditRefused(ValueError):
    """A guard failed or the plan cannot be mapped. Nothing was saved."""


def _as_date(value: Any) -> date | None:
    text = str(value or "")[:10]
    return date.fromisoformat(text) if text else None


def build_edit_body(plan, *, new_from: date | None = None) -> dict:
    """`{"plan": {...}}` for saving `plan` (as the list call returned it, `plan.raw`) with only `from` changed.
    Every other field is copied as read; nothing is guessed (a missing id raises)."""
    raw = plan.raw if isinstance(getattr(plan, "raw", None), dict) else {}
    for key in ("id", "childId"):
        if not raw.get(key):
            raise EditRefused(f"the plan has no {key}")
    parts = raw.get("planParts")
    if not isinstance(parts, list) or not parts:
        raise EditRefused("the plan has no plan parts")
    try:
        mapped = [part_body(p) for p in parts if isinstance(p, dict)]
    except ValueError as exc:
        raise EditRefused(str(exc)) from None
    body = {
        "id": raw["id"],
        "childId": raw["childId"],
        "pricingGroupId": raw.get("pricingGroupId"),
        "ruleGroupId": raw.get("ruleGroupId"),
        "note": raw.get("note"),
        "from": (new_from.isoformat() if new_from else str(raw.get("from") or "")[:10]),
        "to": raw.get("to"),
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


def check_move(plan, new_from: date, today: date, plans: list) -> None:
    """The guards for moving `plan`'s start to `new_from`, given ALL the child's plans. Raises EditRefused.
    The previous plan must still start before the new start: a move onto or past it would swallow that plan,
    which is a delete in effect."""
    start = _as_date(getattr(plan, "from_", None) or (plan.raw or {}).get("from"))
    end = _as_date(getattr(plan, "to", None) or (plan.raw or {}).get("to"))
    if start is None:
        raise EditRefused("the plan has no start date")
    if start <= today:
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


def move_plan_start(editor: PlanEditRest, plan, new_from: date, *, today: date, confirm: bool,
                    plans: list) -> dict:
    """Move a future plan's start. `plans`: ALL the child's plans, read just before. Previews, then saves once.
    Returns {"previewFrom", "previewTo", "saved"}. Without confirm=True only the preview is sent. Callers other
    than the test-child probe must also gate on PLAN_UPDATE_MODE=live, COMMIT_ENABLED and an approval."""
    check_move(plan, new_from, today, plans)
    body = build_edit_body(plan, new_from=new_from)
    plan_id = body["plan"]["id"]
    preview = editor.preview(plan_id, body)
    node = (preview or {}).get("plan") if isinstance(preview, dict) else None
    p_from = str((node or {}).get("from") or "")[:10]
    p_to = str((node or {}).get("to") or "")[:10] or None
    want_to = str(body["plan"]["to"] or "")[:10] or None
    if p_from != new_from.isoformat() or p_to != want_to:
        raise EditRefused(f"the preview came back with other dates ({p_from}..{p_to or 'open'})")
    out = {"previewFrom": p_from, "previewTo": p_to, "saved": False}
    if confirm is not True:
        return out
    logger.info("PLAN EDIT saving plan_id=%s new_from=%s", plan_id, new_from.isoformat())
    editor.save(plan_id, body)
    out["saved"] = True
    return out
