"""famly-sync-contact-probe: the contact sync's HubSpot writes on a TEST deal only (see contact_probe.py)."""

import argparse
import sys

NAME = "famly-sync-contact-probe"
HELP = ("TEST deals only (ONBOARD_TEST_DEAL_IDS): list the deal's contacts, PATCH work_number on one, or move the "
        "Bill Payer label to one; write steps only say what they would send unless --confirm")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--deal-id", required=True)
    parser.add_argument("--step", required=True, choices=("list", "contact-patch", "label-move"))
    parser.add_argument("--contact-id", help="A HubSpot contact on the test deal")
    parser.add_argument("--confirm", action="store_true", help="Send the write (once, never retried)")


def handle(args: argparse.Namespace):
    from actions.adhoc_probe.runner import ProbeRefused
    from actions.onboard import config
    from core.hubspot import HubSpotDealWriter

    from . import contact_probe

    try:
        return contact_probe.run(args.deal_id, args.step, hubspot=HubSpotDealWriter(),
                                 test_deals=config.test_deal_ids(), contact_id=args.contact_id,
                                 confirm=args.confirm)
    except ProbeRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        raise SystemExit(3) from None
