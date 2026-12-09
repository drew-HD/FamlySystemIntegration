"""The Slack clicks for an ad hoc job: Approve / Reject the plan, answer the child-match question, Retry a hold.

Same pattern as actions/onboard/approval.py: a signed Slack interaction (verified upstream in server.py) arrives with
the button's value `<job_id>:<plan hash prefix>:<nonce>`, and the decision is an ATOMIC state change, so a double
click, or a click on a message that has been superseded, does nothing the second time. Anyone in the channel may
click. A click never writes to Famly: it returns the job to `queued` with the decision recorded, and the WORKER
re-plans and acts only if the plan is unchanged. Messages carry no names (the match question is posted by the
worker, not here).
"""

import logging

from integrations import slack

from . import config, store

logger = logging.getLogger(__name__)

HASH_PREFIX = 16

MSG_APPROVED = "✅ Approved. The worker will re-check the plan and then act on it."
MSG_REJECTED = "🚫 Rejected. Nothing was written."
MSG_MATCH_YES = "✅ Noted: that is the child. The worker will plan again and post the booking for approval."
MSG_MATCH_NEW = "✅ Noted: create a new child. The worker will plan again and post the booking for approval."
MSG_MATCH_SIBLING = ("✅ Noted: a sibling, create a new child. The worker will plan again and post the booking for "
                     "approval.")
MSG_HANDLED = "This request has already been handled."
MSG_STALE = "⚠️ This request is out of date (the plan changed). Use the newer message."
MSG_UNKNOWN = "⚠️ Unknown ad hoc job."
MSG_RETRY_QUEUED = "🔁 Retry queued. The worker will read the deal again."
MSG_RETRY_HANDLED = "This Retry has already been used. Nothing new was started."
MSG_RETRY_STALE = "⚠️ This Retry button is out of date. Use the newer message."
MSG_RETRY_BUSY = "A job for this deal is already queued or running. Nothing new was started."
MSG_RETRY_DONE = "This deal has already been done. Nothing was queued."
MSG_RETRY_OFF = "The ad hoc pipeline is switched off. Nothing was queued."

_RESULT_CODES = {
    MSG_APPROVED: "approved", MSG_REJECTED: "rejected", MSG_MATCH_YES: "match_confirmed", MSG_MATCH_NEW: "match_new",
    MSG_MATCH_SIBLING: "match_sibling",
    MSG_HANDLED: "already_handled", MSG_STALE: "stale", MSG_UNKNOWN: "unknown", MSG_RETRY_QUEUED: "retry_queued",
    MSG_RETRY_HANDLED: "retry_already_used", MSG_RETRY_STALE: "retry_stale", MSG_RETRY_BUSY: "retry_job_active",
    MSG_RETRY_DONE: "retry_already_done", MSG_RETRY_OFF: "retry_mode_off",
}


def button_value(job_id: str, plan_hash: str, nonce: str | None, child_id: str | None = None) -> str:
    """`child_id`: on a "That's <name>" button when the question offers several Famly children."""
    value = f"{job_id}:{plan_hash[:HASH_PREFIX]}:{nonce or ''}"
    return f"{value}:{child_id}" if child_id else value


def _parse(value: str | None) -> tuple[str | None, str | None, str | None]:
    if not value or ":" not in value:
        return None, None, None
    job_id, _, rest = value.partition(":")
    prefix, _, rest = rest.partition(":")
    nonce = rest.partition(":")[0]
    return job_id or None, prefix or None, nonce or None


def _picked_child(value: str | None) -> str | None:
    """The Famly child id a "That's <name>" button carries (the 4th part), if any."""
    parts = (value or "").split(":", 3)
    return parts[3] or None if len(parts) == 4 else None


def _candidates(job) -> list[str]:
    """The Famly children the job's planned question offered (from the stored plan, never from the button)."""
    return [str(c) for c in (((job.plan or {}).get("match") or {}).get("candidateIds") or [])]


def handle_click(action_id: str, value: str | None, user: str | None) -> str:
    """Act on a verified click. Never raises; returns the text to show. One INFO line per click (ids and codes)."""
    try:
        text = _decide(action_id, value, user)
    except Exception as exc:  # noqa: BLE001 - a click must never raise into the web route
        logger.error("ADHOC CLICK failed: %s", type(exc).__name__)
        text = MSG_UNKNOWN
    logger.info("ADHOC CLICK action=%s job=%s result=%s", action_id, _parse(value)[0],
                _RESULT_CODES.get(text, "unknown"))
    return text


CARRIED_ON_RETRY = ("new", "sibling")

# The child-match answers: button -> (the job's match_decision, the reply). "sibling" plans like "new" and, once the
# child is created, records it as a sibling of the candidate in the children registry.
MATCH_ANSWERS = {
    slack.ACTION_ADHOC_MATCH_YES: ("confirmed", MSG_MATCH_YES),
    slack.ACTION_ADHOC_MATCH_NEW: ("new", MSG_MATCH_NEW),
    slack.ACTION_ADHOC_MATCH_SIBLING: ("sibling", MSG_MATCH_SIBLING),
}


def _decide(action_id: str, value: str | None, user: str | None) -> str:
    job_id, prefix, nonce = _parse(value)
    job = store.get(job_id) if job_id else None
    if job is None:
        return MSG_UNKNOWN
    if action_id == slack.ACTION_ADHOC_RETRY:
        return _retry(job, nonce, user)

    # Everything else answers a request the job is currently waiting on.
    if job.status != store.AWAITING_APPROVAL:
        return MSG_HANDLED
    if not job.approval_nonce or nonce != job.approval_nonce:
        return MSG_STALE
    if action_id == slack.ACTION_ADHOC_REJECT:
        if store.transition(job.id, store.AWAITING_APPROVAL, store.HELD, last_error_code="approval_rejected",
                            approval_nonce=None):
            logger.info("ADHOC REJECTED job=%s deal=%s user=%s -- nothing written", job.id, job.deal_id, user)
            return MSG_REJECTED
        return MSG_HANDLED
    if not job.plan_hash or not prefix or not job.plan_hash.startswith(prefix):
        return MSG_STALE

    if action_id == slack.ACTION_ADHOC_APPROVE and job.question == "plan":
        if store.transition(job.id, store.AWAITING_APPROVAL, store.QUEUED, approved_hash=job.plan_hash,
                            approval_nonce=None):
            logger.info("ADHOC APPROVED job=%s deal=%s user=%s", job.id, job.deal_id, user)
            return MSG_APPROVED
        return MSG_HANDLED
    if action_id in MATCH_ANSWERS and job.question == "match":
        decision, message = MATCH_ANSWERS[action_id]
        fields: dict = {"match_decision": decision}
        candidates = _candidates(job)
        if decision == "confirmed":
            picked = _picked_child(value) or job.candidate_child_id
            if not picked or picked not in candidates:       # only a child the question offered
                return MSG_STALE
            fields["candidate_child_id"] = picked
        elif decision == "sibling":
            if not candidates:
                return MSG_STALE
            fields["sibling_ids"] = candidates
        if store.transition(job.id, store.AWAITING_APPROVAL, store.QUEUED, approval_nonce=None, **fields):
            logger.info("ADHOC MATCH job=%s deal=%s decision=%s user=%s", job.id, job.deal_id, decision, user)
            return message
        return MSG_HANDLED
    return MSG_STALE                      # a button that does not fit the question the job is asking


def _retry(job, nonce, user) -> str:
    """Retry on a hold notice: the same enqueue as `adhoc-enqueue` (mode checked, a fresh job that plans again).
    Only the CURRENT notice's nonce counts, and it is spent atomically, so a second press does nothing."""
    if job.status != store.HELD or not job.approval_nonce:
        return MSG_RETRY_HANDLED
    if nonce != job.approval_nonce:
        return MSG_RETRY_STALE
    mode = config.mode()
    if mode == config.MODE_OFF:
        return MSG_RETRY_OFF
    if not store.consume_hold_nonce(job.id, nonce):
        return MSG_RETRY_HANDLED
    # A "new" / "sibling" answer is carried to the fresh job in the same INSERT, so it is not asked again. It never
    # overrides a match the deal carries (planner: force_new only when nothing matched). "That's the child" is NOT
    # carried: the planner applies it before the deal's own match, so after a HubSpot fix it could book the wrong child.
    carried = job.match_decision if job.match_decision in CARRIED_ON_RETRY else None
    result = store.enqueue(job.deal_id, mode, source=job.source, match_decision=carried,
                           candidate_child_id=job.candidate_child_id if carried else None,
                           sibling_ids=job.sibling_ids if carried == "sibling" else None)
    logger.info("ADHOC RETRY job=%s deal=%s result=%s new_job=%s user=%s", job.id, job.deal_id, result.outcome,
                result.job.id, user)
    return {store.CREATED: MSG_RETRY_QUEUED, store.ALREADY_QUEUED: MSG_RETRY_BUSY,
            store.ALREADY_DONE: MSG_RETRY_DONE}[result.outcome]
