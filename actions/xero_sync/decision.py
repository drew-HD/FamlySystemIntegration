"""Slack clicks on the Xero invoice sync's question about an invoice's adjustment (CUSTOM / CREDIT) lines.
Value `<famly_invoice_id>:<nonce>` (Drew 2026-12-10).

A click only stores the decision (once, nonce checked, so a double click or an old message does nothing). It never
writes to Xero: the next `xero-invoices-sync` run applies it, and only while the invoice's lines are unchanged.
"""

import logging

from integrations import slack

from . import invoices, store

logger = logging.getLogger(__name__)

CHOICE = {
    slack.ACTION_XERO_FEES: invoices.D_PLAN,
    slack.ACTION_XERO_ADHOC: invoices.D_ADHOC,
    slack.ACTION_XERO_SPLIT: invoices.D_SPLIT,
    slack.ACTION_XERO_LEAVE_OUT: invoices.D_LEAVE_OUT,
    slack.ACTION_XERO_SKIP: invoices.D_SKIP,
}
LABEL = {invoices.D_PLAN: "take them off the fees", invoices.D_ADHOC: "take them off the ad hoc",
         invoices.D_SPLIT: "split them between fees and ad hoc", invoices.D_LEAVE_OUT: "leave out the ad hoc",
         invoices.D_SKIP: "keep the invoice out of Xero"}
MSG_HANDLED = "This question has already been answered."
MSG_STALE = "⚠️ This question is out of date. Use the newer message."
MSG_UNKNOWN = "⚠️ Unknown Xero invoice question."


def handle_click(action_id: str, value: str | None, user: str | None) -> str:
    famly_id, _, nonce = (value or "").partition(":")
    choice = CHOICE.get(action_id)
    try:
        result = store.decide(famly_id, nonce, choice, user) if famly_id and choice else store.D_UNKNOWN
    except Exception as exc:  # noqa: BLE001 - a click must never raise into the web route
        logger.error("XERO DECISION CLICK failed: %s", type(exc).__name__)
        result = store.D_UNKNOWN
    logger.info("XERO DECISION CLICK action=%s invoice=%s result=%s", action_id, famly_id, result)
    if result == store.D_OK:
        return f"✅ Recorded: {LABEL[choice]}. The next Xero invoice sync run applies it."
    return {store.D_HANDLED: MSG_HANDLED, store.D_STALE: MSG_STALE}.get(result, MSG_UNKNOWN)
