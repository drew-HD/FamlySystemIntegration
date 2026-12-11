"""hubspot-email-restore: one-off; put back the contact emails HubSpot's Xero app blanked on 2026-12-10. Dry run
unless --confirm. See runner.py."""

import argparse

from core.logging_setup import configure_logging

NAME = "hubspot-email-restore"
HELP = ("One-off: restore contact emails blanked by HubSpot's Xero app on/after 2026-12-10 from HubSpot's "
        "property history (set emails never touched). Dry run unless --confirm; CSV in reports/")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--confirm", action="store_true",
                        help="Write: one PATCH of email per contact, never retried")
    parser.add_argument("--source-id", action="append", default=[],
                        help="An unlabelled integration id (from the dry run's blanked_by column) to treat as Xero")


def handle(args: argparse.Namespace):
    from core.hubspot import HubSpotClient, HubSpotDealWriter

    from . import runner

    configure_logging()
    hubspot = HubSpotDealWriter() if args.confirm else HubSpotClient()
    return runner.run(hubspot, confirm=args.confirm, source_ids=args.source_id)
