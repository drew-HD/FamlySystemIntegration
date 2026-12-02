"""famly-webhook-summary: read-only summary of the recorded Famly webhook shapes (reports/famly_webhooks/)."""

import argparse

from . import probe

NAME = "famly-webhook-summary"
HELP = "Summarise recorded Famly webhooks (events, signature scheme per site, body key paths). Read-only"


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--date", metavar="YYYY-MM-DD", help="Only this day's file (default: all)")


def handle(args: argparse.Namespace):
    return probe.summarise(day=args.date)
