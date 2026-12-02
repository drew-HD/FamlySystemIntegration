"""Web handler for the `child_creation` action (Drew, 2026-12-02): a HubSpot workflow asks for a deal's Famly CHILD,
CONTACTS and BILL PAYER to be created, whatever the deal's pipeline or stage (e.g. an old Ad Hoc deal whose sessions
are all past, which the ad hoc worker holds).

    {"action": "child_creation", "dealId": <the deal record id>}

THIS DOES NO WORK. It queues an onboarding job with source `child_creation` (actions/onboard/store.py) and returns
at once: no Famly call, no HubSpot call. The onboarding worker then plans it in the create-only scope (no join, no
booking, no tag; the first day is the deal's start date, else its first ad hoc session; the 4th-birthday end date
default), asks Gate A in Slack, and writes only after Approve. No deal allow-list (live mode and Gate A only).

    200  queued | already_queued | already_done   (data.jobId set)
    200  refused_mode_off                         ONBOARD_MODE is off (no job)
    400  dealId missing or not digits only
    500  a genuine internal error

Ids and codes only; an exception is logged by TYPE only.
"""

import logging

from actions.onboard import config, store
from actions.onboard import web as onboard_web

logger = logging.getLogger(__name__)

ACTION_NAME = "child_creation"
SOURCE = config.CHILD_CREATION_SOURCE


def handle(payload: dict) -> tuple[dict, int]:
    deal_id = onboard_web.parse_deal_id(payload.get("dealId") if isinstance(payload, dict) else None)
    if deal_id is None:
        data = onboard_web._data("bad_request")
        data["errors"] = ["dealId must be a deal id: digits only"]
        logger.info("child_creation webhook: outcome=bad_request")
        return data, 400
    try:
        mode = config.mode()
        if mode == config.MODE_OFF:
            logger.info("child_creation webhook: outcome=%s deal=%s", onboard_web.OUTCOME_MODE_OFF, deal_id)
            return onboard_web._data(onboard_web.OUTCOME_MODE_OFF), 200
        result = store.enqueue(deal_id, mode, source=SOURCE)
    except Exception as exc:  # noqa: BLE001 - a genuine fault: HubSpot should retry
        logger.error("child_creation webhook: internal error %s", type(exc).__name__)
        data = onboard_web._data("internal_error")
        data["errors"] = ["internal error"]
        return data, 500
    outcome = {store.CREATED: onboard_web.OUTCOME_QUEUED, store.ALREADY_QUEUED: onboard_web.OUTCOME_ALREADY_QUEUED,
               store.ALREADY_DONE: onboard_web.OUTCOME_ALREADY_DONE}[result.outcome]
    logger.info("child_creation webhook: outcome=%s deal=%s job=%s", outcome, deal_id, result.job.id)
    return onboard_web._data(outcome, result.job), 200
