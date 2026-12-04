"""Slack clicks on a plan change approval (Approve / Reject). Value `<job_id>:<nonce>`.

A click never writes to Famly: Approve moves the job awaiting_approval -> approved (atomic, nonce checked, so a
double click or an old message does nothing) and approves the previewed plan_update row; the commit step writes
it later, re-checking everything. An expired preview (plan_update's 96 h window) holds the job instead.
"""

import logging

from actions.plan_update import runner as plan_update
from integrations import slack

from . import store

logger = logging.getLogger(__name__)

MSG_APPROVED = "✅ Approved. The new plan will be written to Famly by the commit step (re-checked first)."
MSG_REJECTED = "🚫 Rejected. Nothing was written."
MSG_EXPIRED = "⚠️ The preview has expired. Nothing was written: queue the change again for a new preview."
MSG_HANDLED = "This request has already been handled."
MSG_STALE = "⚠️ This request is out of date. Use the newer message."
MSG_UNKNOWN = "⚠️ Unknown plan change job."
_RESULT = {MSG_APPROVED: "approved", MSG_REJECTED: "rejected", MSG_EXPIRED: "expired", MSG_HANDLED: "handled",
           MSG_STALE: "stale"}


def button_value(job_id: str, nonce: str) -> str:
    return f"{job_id}:{nonce}"


def handle_click(action_id: str, value: str | None, user: str | None) -> str:
    try:
        text = _decide(action_id, value, user)
    except Exception as exc:  # noqa: BLE001 - a click must never raise into the web route
        logger.error("PLAN CHANGE CLICK failed: %s", type(exc).__name__)
        text = MSG_UNKNOWN
    logger.info("PLAN CHANGE CLICK action=%s job=%s result=%s", action_id, (value or "").partition(":")[0],
                _RESULT.get(text, "unknown"))
    return text


def _decide(action_id: str, value: str | None, user: str | None) -> str:
    job_id, _, nonce = (value or "").partition(":")
    job = store.get(job_id) if job_id else None
    if job is None:
        return MSG_UNKNOWN
    if job.status != store.AWAITING_APPROVAL:
        return MSG_HANDLED
    if not job.approval_nonce or nonce != job.approval_nonce:
        return MSG_STALE
    if action_id == slack.ACTION_PLAN_CHANGE_APPROVE:
        if not store.transition(job.id, store.AWAITING_APPROVAL, store.APPROVED, approval_nonce=None):
            return MSG_HANDLED
        if not plan_update.approve(job.update_id, user):
            store.transition(job.id, store.APPROVED, store.HELD, hold_code="preview_expired")
            return MSG_EXPIRED
        return MSG_APPROVED
    if action_id == slack.ACTION_PLAN_CHANGE_REJECT:
        if not store.transition(job.id, store.AWAITING_APPROVAL, store.REJECTED, approval_nonce=None):
            return MSG_HANDLED
        if job.update_id:
            plan_update.reject(job.update_id, user)
        return MSG_REJECTED
    return MSG_UNKNOWN
