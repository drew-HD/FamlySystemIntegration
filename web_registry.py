"""Registry of web actions, mirroring the CLI's ACTIONS list in main.py.

`server.py` is a router: it authenticates, reads the `action` field, and looks
the handler up here. It never imports an action module itself, so it does not
grow per-action logic.

FUTURE ACTIONS PLUG IN HERE. To add one:

    1. create `actions/<name>/web.py` exposing:
         ACTION_NAME = "<name>"
         handle(payload: dict) -> tuple[dict, int]
    2. import it below and add one entry to ACTIONS.

Nothing in server.py changes. The handler returns its own data dict and HTTP
status; the router wraps it in the standard envelope and classifies any
exception it raises.
"""

from actions.additional_plan import web as additional_plan_web
from actions.contact_lookup import web as contact_lookup_web
from actions.create_timeline import web as create_timeline_web
from actions.plan_status import web as plan_status_web
from actions.delete_plans import web as delete_plans_web  # TEMPORARY -- see its module docstring
from actions.adhoc import approval as adhoc_approval
from actions.onboard import approval as onboard_approval
from actions.onboard import web as onboard_web
from actions.child_creation import web as child_creation_web
from actions.famly_webhook import web as famly_webhook_web
from actions.adhoc import web as adhoc_web
from actions.deposit import approval as deposit_approval
from actions.xero_sync import decision as xero_decision
from actions.deposit import web as deposit_web
from actions.plan_change import approval as plan_change_approval
from actions.plan_change import web as plan_change_web
from actions.plan_write import approval as plan_write_approval
from integrations import slack as _slack
from actions.plan_write import web as plan_write_web
from actions.plan_update import web as plan_update_web
from actions.queue_timeline import web as queue_timeline_web
from actions.urn_lookup import web as urn_lookup_web  # TEMPORARY -- see its module docstring

# One line per action. ACTION_NAME -> handler.
ACTIONS = {
    plan_write_web.ACTION_NAME: plan_write_web.handle,
    plan_status_web.ACTION_NAME: plan_status_web.handle,
    additional_plan_web.ACTION_NAME: additional_plan_web.handle,
    plan_update_web.ACTION_NAME: plan_update_web.handle,  # preview only; PLAN_UPDATE_MODE default off
    create_timeline_web.ACTION_NAME: create_timeline_web.handle,
    queue_timeline_web.ACTION_NAME: queue_timeline_web.handle,
    urn_lookup_web.ACTION_NAME: urn_lookup_web.handle,  # TEMPORARY backfill utility
    contact_lookup_web.ACTION_NAME: contact_lookup_web.handle,  # read-only HubSpot id linking
    onboard_web.ACTION_NAME: onboard_web.handle,  # enqueue only: no Famly or HubSpot call
    child_creation_web.ACTION_NAME: child_creation_web.handle,  # enqueue only (child, contacts, bill payer)
    adhoc_web.ACTION_NAME: adhoc_web.handle,  # enqueue only: no Famly or HubSpot call
    deposit_web.ACTION_NAME: deposit_web.handle,  # enqueue only: no Famly or HubSpot call
    plan_change_web.ACTION_NAME: plan_change_web.handle,  # enqueue only: no Famly or HubSpot call
    delete_plans_web.ACTION_NAME: delete_plans_web.handle,  # TEMPORARY, DESTRUCTIVE clean-up utility
}

# Slack button clicks. The router verifies the signature and identifies the
# action; the decision -- and the only write path to Famly -- lives in the
# action, so server.py stays free of per-action logic.
SLACK_CLICK_HANDLER = plan_write_approval.handle_click
SLACK_SUBMISSION_HANDLER = plan_write_approval.handle_adjust_submission


def get_handler(action: str):
    """The handler for `action`, or None when it is not registered."""
    return ACTIONS.get(action)


def handle_slack_click(
    action_id: str, preview_id, user, trigger_id=None, response_url=None
):
    """Act on a verified Slack button click.

    Returns the message text to show, or None when there is nothing to say
    (opening a modal leaves the original message alone).
    """
    # Onboarding Gate A buttons carry a job, not a plan preview.
    if action_id in _slack.ONBOARD_ACTIONS:
        return onboard_approval.handle_click(action_id, preview_id, user)
    # Ad hoc pipeline buttons carry an ad hoc job.
    if action_id in _slack.ADHOC_ACTIONS:
        return adhoc_approval.handle_click(action_id, preview_id, user)
    # Deposit approvals carry a deposit job.
    if action_id in _slack.DEPOSIT_ACTIONS:
        return deposit_approval.handle_click(action_id, preview_id, user)
    # Xero invoice sync decisions carry a Famly invoice id.
    if action_id in _slack.XERO_ACTIONS:
        return xero_decision.handle_click(action_id, preview_id, user)
    # Plan change approvals carry a plan change job.
    if action_id in _slack.PLAN_CHANGE_ACTIONS:
        return plan_change_approval.handle_click(action_id, preview_id, user)
    return SLACK_CLICK_HANDLER(
        action_id, preview_id, user, trigger_id, response_url=response_url
    )


def handle_slack_submission(
    preview_id, adjustment, user, response_url=None
) -> dict | None:
    """Act on a verified Slack modal submission.

    Returns a Slack `response_action` body to show an inline validation error,
    or None to close the modal.
    """
    return SLACK_SUBMISSION_HANDLER(
        preview_id, adjustment, user, response_url=response_url
    )


def action_names() -> list[str]:
    """Registered action names, sorted -- used in the 400 for a bad action."""
    return sorted(ACTIONS)


def handle_famly_webhook(site: str, headers: dict, raw: bytes) -> int:
    """Famly webhook for one nursery site (probe: records shapes only). Returns the HTTP status."""
    return famly_webhook_web.handle(site, headers, raw)
