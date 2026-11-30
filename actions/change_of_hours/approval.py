"""Slack clicks on a change of hours approval: Approve / Reject. Value `<job_id>:<nonce>`.

A click never writes to Famly: Approve moves the job awaiting_approval -> approved (atomic, nonce checked) and
marks the plan_update row approved; the worker commits on its next run, re-checking the deal and every guard.
"""

import logging

from actions.plan_update import runner as pu
from integrations import slack

from . import store

logger = logging.getLogger(__name__)

MSG_APPROVED = "✅ Approved. The new plan will be written within a few minutes."
MSG_REJECTED = "🚫 Rejected. Nothing was written."
MSG_EXPIRED = "⚠️ The preview has expired. Nothing was written; queue the deal again."
MSG_HANDLED = "This request has already been handled."
MSG_STALE = "⚠️ This request is out of date. Use the newer message."
MSG_UNKNOWN = "⚠️ Unknown change of hours job."


def handle_click(action_id: str, value: str | None, user: str | None) -> str:
    try:
        text = _decide(action_id, value, user)
    except Exception as exc:  # noqa: BLE001 - a click must never raise into the web route
        logger.error("CHANGE OF HOURS CLICK failed: %s", type(exc).__name__)
        text = MSG_UNKNOWN
    logger.info("CHANGE OF HOURS CLICK action=%s job=%s", action_id, (value or "").partition(":")[0])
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
    if action_id == slack.ACTION_COH_REJECT:
        if not store.transition(job.id, store.AWAITING_APPROVAL, store.REJECTED, approval_nonce=None):
            return MSG_HANDLED
        pu.reject(job.update_id, user)
        return MSG_REJECTED
    if action_id == slack.ACTION_COH_APPROVE:
        if not pu.approve(job.update_id, user):
            store.transition(job.id, store.AWAITING_APPROVAL, store.HELD, hold_code="preview_expired",
                             approval_nonce=None)
            return MSG_EXPIRED
        ok = store.transition(job.id, store.AWAITING_APPROVAL, store.APPROVED, approval_nonce=None)
        return MSG_APPROVED if ok else MSG_HANDLED
    return MSG_UNKNOWN
