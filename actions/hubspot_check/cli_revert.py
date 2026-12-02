"""hubspot-funding-start-revert: one-off; puts back the Funding Start Dates the 2026-12-02 nightly check moved to
the child's start date. Dry run unless --confirm. See revert.py."""

import argparse

from core.logging_setup import configure_logging

NAME = "hubspot-funding-start-revert"
HELP = ("One-off: restore the Funding Start Dates the 2026-12-02 nightly check moved to the child's start date "
        "(only where the value is still the moved one). Dry run unless --confirm; CSV in reports/")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--confirm", action="store_true",
                        help="Write: one PATCH of funding_start_date per deal, never retried")


def handle(args: argparse.Namespace):
    from actions.onboard_audit import runner as audit

    from . import revert

    configure_logging()
    hubspot = audit.ReadOnlyHubSpot()
    result = revert.run(hubspot, confirm=args.confirm)
    result["requests"] = {"hubspot": hubspot.calls}
    return result
