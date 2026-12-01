"""plan-update-probe: move a future plan's start on a TEST child (see probe.py)."""

import argparse
import sys
from datetime import date

NAME = "plan-update-probe"
HELP = ("TEST children only: list a test child's plans, or move a FUTURE plan's start (preview only unless "
        "--confirm) and check Famly moved the previous plan's end")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--site", required=True, choices=("HDCITY", "HDCW", "HDWEST"))
    parser.add_argument("--step", required=True, choices=("list", "move-start"))
    parser.add_argument("--plan-id")
    parser.add_argument("--new-from", type=date.fromisoformat, help="YYYY-MM-DD")
    parser.add_argument("--confirm", action="store_true", help="Save the edit (otherwise preview only)")


def handle(args: argparse.Namespace):
    from core.rest_client import RestClient

    from actions.adhoc_probe.runner import ProbeRefused

    from . import editor, probe

    try:
        return probe.run(args.site, args.step, rest=RestClient(), plan_id=args.plan_id, new_from=args.new_from,
                         confirm=args.confirm)
    except (ProbeRefused, editor.EditRefused) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        raise SystemExit(3) from None
