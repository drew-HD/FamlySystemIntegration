"""famly-sync-run: drain queued Famly Child events (child_sync.py), then Contact events (contact_sync.py), once.
FAMLY_SYNC_MODE off|dry|live; FAMLY_SYNC_BILL_PAYER=on also moves the HubSpot Bill Payer label (live only)."""

import argparse

from . import child_sync, contact_sync

NAME = "famly-sync-run"
HELP = ("Sync queued Famly Child events to the child's operations deal (names, DOB, URN) and Contact events to "
        "the parent's HubSpot contact (name, email, phone, address; Bill Payer label). "
        "FAMLY_SYNC_MODE dry = compare only; live = one PATCH each, never retried")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=int, default=200, help="At most this many events per run (default 200)")


def handle(args: argparse.Namespace):
    return child_sync.run(limit=args.limit, then=contact_sync.drain)
