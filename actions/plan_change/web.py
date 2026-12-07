"""Web handler for `plan_change_enqueue`: the HubSpot workflow's webhook when a change is approved on the deal.

    {"action": "plan_change_enqueue", "dealId": <deal record id>, "kind": "change_of_hours"}

`kind` is change_of_hours (the default), funding_reconfirmation, advanced_fee_extension or leave_date.
ENQUEUE ONLY: no HubSpot or Famly call.
    200  queued | already_queued | refused_mode_off
    400  dealId missing or not digits only, or an unknown kind
    500  a genuine internal error (HubSpot retries)
Only ids and codes are logged.
"""

import logging

from actions.onboard.web import parse_deal_id
from actions.plan_update import runner as plan_update

from . import reader, store

logger = logging.getLogger(__name__)

ACTION_NAME = "plan_change_enqueue"


def _data(outcome: str, job: store.Job | None = None, errors: list | None = None) -> dict:
    return {"outcome": outcome, "jobId": job.id if job else None, "status": job.status if job else None,
            "warnings": [], "errors": errors or []}


def handle(payload: dict) -> tuple[dict, int]:
    payload = payload if isinstance(payload, dict) else {}
    deal_id = parse_deal_id(payload.get("dealId"))
    kind = str(payload.get("kind") or "change_of_hours").strip().lower()
    if deal_id is None or kind not in reader.KINDS:
        logger.info("plan change webhook: outcome=bad_request")
        return _data("bad_request", errors=["dealId must be digits only; kind must be one of "
                                            + ", ".join(reader.KINDS)]), 400
    try:
        if plan_update.Settings.from_env().mode not in ("dry", "live"):
            logger.info("plan change webhook: outcome=refused_mode_off deal=%s", deal_id)
            return _data("refused_mode_off"), 200
        result, job = store.enqueue(deal_id, kind, source="webhook")
    except Exception as exc:  # noqa: BLE001 - a genuine fault: HubSpot should retry
        logger.error("plan change webhook: internal error %s", type(exc).__name__)
        return _data("internal_error", errors=["internal error"]), 500
    outcome = "queued" if result == store.CREATED else "already_queued"
    logger.info("plan change webhook: outcome=%s deal=%s kind=%s job=%s", outcome, deal_id, kind, job.id)
    return _data(outcome, job), 200
