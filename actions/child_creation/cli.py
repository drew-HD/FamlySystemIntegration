"""CLI wiring for child-creation-enqueue: the same as the `child_creation` webhook action, for one deal.

`python main.py child-creation-enqueue --deal-id <id>` queues an onboarding job with source `child_creation`: the
child, contacts and bill payer only, for a deal in any pipeline or stage (actions/child_creation/web.py). The
onboarding worker plans it and asks Gate A in Slack. Refuses when ONBOARD_MODE is off. Ids and codes only.
"""

import argparse
import sys

from actions.onboard import config, store

NAME = "child-creation-enqueue"
HELP = ("Queue a HubSpot deal (any pipeline or stage) for its Famly child, contacts and bill payer only; "
        "refuses when ONBOARD_MODE=off")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--deal-id", metavar="ID", required=True, help="The HubSpot deal id")


def handle(args: argparse.Namespace):
    mode = config.mode()
    if mode == config.MODE_OFF:
        print("ONBOARD_MODE is off; nothing was queued. Set ONBOARD_MODE=dry or live.", file=sys.stderr)
        raise SystemExit(3)
    deal_id = str(args.deal_id).strip()
    if not deal_id.isdigit():
        print("--deal-id must be a HubSpot deal id (digits only); nothing was queued.", file=sys.stderr)
        raise SystemExit(3)
    result = store.enqueue(deal_id, mode, source=config.CHILD_CREATION_SOURCE)
    return {"outcome": result.outcome, "jobId": result.job.id, "status": result.job.status, "mode": mode}
