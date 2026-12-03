"""famly-sync-status: counts of queued Famly webhook events by status and event (ids only, read-only)."""

import argparse

from . import store, web

NAME = "famly-sync-status"
HELP = "Count queued Famly webhook events by status, site and event. Read-only"


def add_args(parser: argparse.ArgumentParser) -> None:
    pass


def handle(args: argparse.Namespace):
    return {"mode": web.sync_mode(), "store": str(store.store_path()), "events": store.counts(),
            "dryChecked": store.dry_checked_count()}
