"""Web handler for `change_of_hours_enqueue`: the HubSpot workflow's webhook when change_of_hours_approval = Yes.

    {"action": "change_of_hours_enqueue", "dealId": <deal record id>}

ENQUEUE ONLY: no HubSpot or Famly call. Authenticated by the router like every other action.
    200  queued | already_queued | refused_mode_off
    400  dealId missing or not digits only
    500  a genuine internal error (HubSpot retries)
Only ids and codes are logged.
"""

import logging

from actions.onboard.web import parse_deal_id

from . import runner, store

logger = logging.getLogger(__name__)

ACTION_NAME = "change_of_hours_enqueue"


def _data(outcome: str, job=None, errors=None) -> dict:
    return {"outcome": outcome, "jobId": job.id if job else None, "status": job.status if job else None,
            "warnings": [], "errors": errors or []}


def handle(payload: dict) -> tuple[dict, int]:
    deal_id = parse_deal_id(payload.get("dealId") if isinstance(payload, dict) else None)
    if deal_id is None:
        logger.info("change of hours webhook: outcome=bad_request")
        return _data("bad_request", errors=["dealId must be a deal id: digits only"]), 400
    try:
        if runner.mode() == runner.MODE_OFF:
            logger.info("change of hours webhook: outcome=refused_mode_off deal=%s", deal_id)
            return _data("refused_mode_off"), 200
        result, job = store.enqueue(deal_id, source="webhook")
    except Exception as exc:  # noqa: BLE001 - a genuine fault: HubSpot should retry
        logger.error("change of hours webhook: internal error %s", type(exc).__name__)
        return _data("internal_error", errors=["internal error"]), 500
    outcome = {store.CREATED: "queued", store.ALREADY_ACTIVE: "already_queued"}[result]
    logger.info("change of hours webhook: outcome=%s deal=%s job=%s", outcome, deal_id, job.id)
    return _data(outcome, job), 200
