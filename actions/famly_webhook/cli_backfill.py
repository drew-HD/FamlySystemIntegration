"""famly-sync-backfill: one-off Famly -> HubSpot sync of every active, not Ad Hoc Only, Famly child (backfill.py).
Dry unless --confirm. Never moves the Bill Payer label, never posts to Slack: a CSV in reports/ lists the rest."""

import argparse

from . import backfill

NAME = "famly-sync-backfill"
HELP = ("One-off: sync every active Famly child (not Ad Hoc Only) and its parents to HubSpot, as famly-sync-run "
        "does; dry unless --confirm; no Bill Payer label moves, no Slack; CSV of issues in reports/")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--confirm", action="store_true", help="Send the PATCHes (default: dry, compare only)")
    parser.add_argument("--limit", type=int, default=None, help="At most this many children (by id)")


def handle(args: argparse.Namespace):
    return backfill.run(confirm=args.confirm, limit=args.limit)
