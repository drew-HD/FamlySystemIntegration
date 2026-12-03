"""famly-sync-run: drain queued Famly Child webhook events once (child_sync.py). FAMLY_SYNC_MODE off|dry|live."""

import argparse

from . import child_sync

NAME = "famly-sync-run"
HELP = ("Sync queued Famly Child events to the child's operations deal (names, DOB, URN). "
        "FAMLY_SYNC_MODE dry = compare only; live = one PATCH per child, never retried")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=int, default=200, help="At most this many events per run (default 200)")


def handle(args: argparse.Namespace):
    return child_sync.run(limit=args.limit)
