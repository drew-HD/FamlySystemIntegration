"""Slack clicks on a plan change approval (Approve / Reject). Value `<job_id>:<nonce>`.

A click never writes to Famly: Approve moves the job awaiting_approval -> approved (atomic, nonce checked, so a
double click or an old message does nothing) and approves the previewed plan_update row; the commit step writes
it later, re-checking everything. An expired preview (plan_update's 96 h window) holds the job instead.
A Reject or an expired preview sets the deal's famly_change_of_hours_status to needs_attention (Drew 2026-12-07;
note `rejected` or the hold code): one PATCH, never retried, never raises into the click.
"""

import logging

from actions.plan_update import runner as plan_update
from integrations import slack

from . import store

logger = logging.getLogger(__name__)


def _writer():
    from core.hubspot import HubSpotDealWriter
    return HubSpotDealWriter()


def _needs_attention(job: store.Job, note: str) -> None:
    from core.hubspot import CHANGE_OF_HOURS_NEEDS_ATTENTION
    if job.kind != "change_of_hours":
        return  # only change of hours has a HubSpot status property
    try:
        _writer().write_change_of_hours_status(job.deal_id, CHANGE_OF_HOURS_NEEDS_ATTENTION, note)
    except Exception as exc:  # noqa: BLE001 - the click's answer must not depend on HubSpot
        logger.error("PLAN CHANGE STATUS job=%s deal=%s value=needs_attention failed: %s", job.id, job.deal_id,
                     type(exc).__name__)
        from integrations.deal_owner import with_owner
        slack.post_notice(with_owner(f"⚠️ Could not set the Famly change of hours status to `needs_attention` on deal "
                                     f"{job.deal_id} ({note}). Set it by hand.", job.deal_id))
        return
    logger.info("PLAN CHANGE STATUS job=%s deal=%s value=needs_attention note=%s", job.id, job.deal_id, note)

MSG_APPROVED = "✅ Approved. The change will be written to Famly by the commit step (re-checked first)."
MSG_REJECTED = "🚫 Rejected. Nothing was written."
MSG_EXPIRED = ("⚠️ The preview could not be approved (expired or already handled). Nothing was written: queue the "
               "change again for a new preview.")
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


def _why_not_approved(update_id: str | None) -> str:
    """The hold code when the plan_update row could not be approved."""
    try:
        from actions.plan_update import store as update_store
        row = update_store.get(update_id) if update_id else None
    except Exception:  # noqa: BLE001
        return "approve_failed"
    if row is None:
        return "preview_missing"
    return "preview_expired" if row.is_expired else "preview_not_pending"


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
        try:
            approved = plan_update.approve(job.update_id, user)
        except Exception as exc:  # noqa: BLE001 - never leave the job approved without its approved update row
            logger.error("PLAN CHANGE approve job=%s failed: %s", job.id, type(exc).__name__)
            approved = False
        if not approved:
            code = _why_not_approved(job.update_id)
            store.transition(job.id, store.APPROVED, store.HELD, hold_code=code)
            _needs_attention(job, code)
            return MSG_EXPIRED
        return MSG_APPROVED
    if action_id == slack.ACTION_PLAN_CHANGE_REJECT:
        if not store.transition(job.id, store.AWAITING_APPROVAL, store.REJECTED, approval_nonce=None):
            return MSG_HANDLED
        if job.update_id:
            plan_update.reject(job.update_id, user)
        _needs_attention(job, "rejected")
        return MSG_REJECTED
    return MSG_UNKNOWN
