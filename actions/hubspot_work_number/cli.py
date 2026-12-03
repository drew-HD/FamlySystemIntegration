"""hubspot-work-number-migrate: one-off; copy `work_contact_number` into `work_number`. Dry run unless --confirm.
See runner.py."""

import argparse

from core.logging_setup import configure_logging

NAME = "hubspot-work-number-migrate"
HELP = ("One-off: copy each contact's work_contact_number into the new work_number property where it is empty "
        "(different values listed, never overwritten). Dry run unless --confirm; CSV in reports/")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--confirm", action="store_true",
                        help="Write: batches of 100 contacts, each sent once, never retried")


def handle(args: argparse.Namespace):
    from core.hubspot import HubSpotClient, HubSpotDealWriter

    from . import runner

    configure_logging()
    hubspot = HubSpotDealWriter() if args.confirm else HubSpotClient()
    return runner.run(hubspot, confirm=args.confirm)
