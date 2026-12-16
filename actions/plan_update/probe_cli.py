"""plan-update-probe: move a future plan's start on a TEST child (see probe.py)."""

import argparse
import sys
from datetime import date

NAME = "plan-update-probe"
HELP = ("TEST children only: list a test child's plans, move a FUTURE plan's start (move-start), set a plan's "
        "end (set-end), give a FUTURE plan new days (set-days), copy a plan to new dates (copy) or delete the plans after a date (delete-after); "
        "preview or list only unless --confirm")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--site", required=True, choices=("HDCITY", "HDCW", "HDWEST"))
    parser.add_argument("--step", required=True, choices=("list", "move-start", "set-end", "set-days", "delete-after",
                                                          "copy"))
    parser.add_argument("--plan-id")
    parser.add_argument("--new-from", type=date.fromisoformat, help="YYYY-MM-DD")
    parser.add_argument("--new-to", type=date.fromisoformat, help="YYYY-MM-DD, Famly's exclusive end (set-end)")
    parser.add_argument("--after", type=date.fromisoformat, help="YYYY-MM-DD: delete plans starting after it")
    parser.add_argument("--days", help="set-days: MONDAY,WEDNESDAY (the plan's first booked session on each day)")
    parser.add_argument("--started", action="store_true",
                        help="move-start, set-end, delete-after: allow a plan that has started (or ended)")
    parser.add_argument("--confirm", action="store_true", help="Save the edit (otherwise preview only)")


def handle(args: argparse.Namespace):
    from core.rest_client import RestClient

    from actions.adhoc_probe.runner import ProbeRefused

    from . import editor, probe

    try:
        return probe.run(args.site, args.step, rest=RestClient(), plan_id=args.plan_id, new_from=args.new_from,
                         new_to=args.new_to, after=args.after, confirm=args.confirm, started=args.started,
                         days=[d.strip().upper() for d in (args.days or "").split(",") if d.strip()] or None)
    except (ProbeRefused, editor.EditRefused) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        raise SystemExit(3) from None
