"""adhoc-fte-check: nightly, read-only check that including ad hoc never lowers a room's FTE (cron). See
runner.py. Exit 1 when a Famly read failed or a due Slack post failed."""

import argparse
import logging
import sys

from core.logging_setup import configure_logging

NAME = "adhoc-fte-check"
HELP = ("Nightly, read-only: flag any room or nursery whose monthly FTE (this month and the next two) is lower "
        "with ad hoc included than without, and name the ad hoc bookings on closed days behind it; posts new "
        "issues to Slack. --dry-run: no Slack, no state; the message is printed instead")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dry-run", action="store_true",
                        help="No Slack, no state file; prints the Slack message")


def handle(args: argparse.Namespace):
    from core.client import GraphQLClient

    from . import runner

    configure_logging()
    try:
        result = runner.run(GraphQLClient(), dry_run=args.dry_run)
    except runner.CheckAborted as exc:
        print(f"adhoc-fte-check stopped: {exc.code}", file=sys.stderr)
        raise SystemExit(1) from None
    for text in result.pop("messages", []):       # dry run: the Slack text, to the terminal only (names allowed)
        print(text + "\n", file=sys.stderr)
    if result.get("postFailed"):
        logging.getLogger(__name__).error("adhoc-fte-check: Slack post failed, state not saved")
        raise SystemExit(1)
    return result
