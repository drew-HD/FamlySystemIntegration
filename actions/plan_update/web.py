"""Web handler for plan_update_preview: preview only, never writes.

Body: {"childId": "...", "effectiveDate": "YYYY-MM-DD", "sessions": [{"sessionId": "...", "day": "MONDAY"}],
       "funding": {"hours": 15, "fundingTypeIds": ["..."], "method": "..."}}
`sessions` and `funding` are each optional (at least one). PLAN_UPDATE_MODE off -> 403, nothing read.
The Slack approval message and buttons are not built yet (see docs/plans/plan-update.md).
"""

from dataclasses import asdict
from datetime import date

from actions.plan_write.hubspot_intake import unwrap_payload

from . import runner

ACTION_NAME = "plan_update_preview"


def request_from_payload(payload: dict) -> runner.UpdateRequest:
    body = unwrap_payload(payload)
    try:
        effective = date.fromisoformat(str(body.get("effectiveDate") or "")[:10])
    except ValueError as exc:
        raise runner.PlanUpdateError("bad_effective_date", "effectiveDate must be YYYY-MM-DD") from exc
    sessions = body.get("sessions")
    if sessions is not None:
        if not isinstance(sessions, list) or not all(isinstance(s, dict) for s in sessions):
            raise runner.PlanUpdateError("bad_sessions", "sessions must be a list of {sessionId, day}")
        sessions = [runner.SessionChoice(str(s.get("sessionId") or ""), str(s.get("day") or "").upper())
                    for s in sessions]
    funding = body.get("funding")
    if funding is not None:
        if not isinstance(funding, dict):
            raise runner.PlanUpdateError("bad_funding", "funding must be an object")
        funding = runner.FundingChange(hours=funding.get("hours"), minutes=funding.get("minutes"),
                                       funding_type_ids=funding.get("fundingTypeIds"),
                                       method=funding.get("method"))
    return runner.UpdateRequest(str(body.get("childId") or ""), effective, sessions=sessions, funding=funding)


def handle(payload: dict, *, settings=None, reader=None, client=None, today=None) -> tuple[dict, int]:
    settings = settings or runner.Settings.from_env()
    if settings.mode not in ("dry", "live"):
        return {"errors": [f"PLAN_UPDATE_MODE is {settings.mode}"]}, 403
    try:
        proposal = runner.propose(request_from_payload(payload), settings=settings, reader=reader,
                                  client=client, today=today)
    except runner.PlanUpdateError as exc:
        return {"errors": [exc.code], "detail": str(exc)}, 422
    data = asdict(proposal)
    data.pop("body", None)  # the full body stays in the store, not in the webhook reply
    return data, 200
