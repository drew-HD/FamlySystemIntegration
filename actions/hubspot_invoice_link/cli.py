"""hubspot-invoice-link: link HubSpot invoices (synced by HubSpot's Xero app) to the bill payer contact and deals by
BP code. Dry run unless --confirm. Nightly cron. See runner.py."""

import argparse
import sys
from pathlib import Path

from core.logging_setup import configure_logging

NAME = "hubspot-invoice-link"
HELP = ("Link HubSpot invoices from our Xero push to the contact with the payer's famly_bill_payer_code and the "
        "child's operations deals (adds links only). Dry run unless --confirm; CSV in reports/")
LOCK = Path("var/hubspot_invoice_link.lock")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--confirm", action="store_true", help="Write: one request per missing link, never retried")


def handle(args: argparse.Namespace):
    from actions.hubspot_bp_code.cli import payer_children
    from actions.pull_roster.runner import _public_client
    from actions.registry.lookup import operations_deals
    from core.hubspot import HubSpotClient, HubSpotDealWriter
    from core.worker_loop import file_lock

    from . import runner

    configure_logging()
    with file_lock(LOCK) as held:
        if not held:
            print("Refused: another hubspot-invoice-link run holds the lock", file=sys.stderr)
            raise SystemExit(3)
        hubspot = HubSpotDealWriter() if args.confirm else HubSpotClient()
        return runner.run(hubspot, payer_children(_public_client()), operations_deals, confirm=args.confirm)
