"""hubspot-nightly-check: the nightly check of funding, date and fee properties on open Operations
deals (cron). See runner.py. Exit 1 when the HubSpot read failed or a due Slack post failed."""

import argparse
import logging
import sys

from core.logging_setup import configure_logging

NAME = "hubspot-nightly-check"
HELP = ("Nightly: check funded Operations deals for funding dates changed since the plan was made and misaligned "
        "dates; moves funding that starts before the child to the start date (the only HubSpot write); posts the "
        "open issues to Slack. "
        "--dry-run: no Slack, no state; the message is printed instead")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dry-run", action="store_true",
                        help="Read and report only: no HubSpot write, no Slack, no state file; prints the Slack message")


def handle(args: argparse.Namespace):
    from actions.onboard_audit import runner as audit

    from . import runner

    configure_logging()
    hubspot = audit.ReadOnlyHubSpot()
    try:
        result = runner.run(hubspot, dry_run=args.dry_run)
    except runner.CheckAborted as exc:
        print(f"hubspot-nightly-check stopped: {exc.code}", file=sys.stderr)
        raise SystemExit(1) from None
    for text in result.pop("messages", []):       # dry run: the Slack text, to the terminal only (names allowed)
        print(text + "\n", file=sys.stderr)
    result["requests"] = {"hubspot": hubspot.calls}
    if result.get("postFailed"):
        logging.getLogger(__name__).error("hubspot-nightly-check: Slack post failed, state not saved")
        raise SystemExit(1)
    return result
