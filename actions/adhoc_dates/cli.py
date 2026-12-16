"""adhoc-leave-dates: list (default) or make the nightly leave date and tag changes for ad hoc children. runner.py."""

import argparse
import sys

from . import rules

NAME = "adhoc-leave-dates"
HELP = (f"Ad hoc children with no current or future plan: add the Ad Hoc Only tag; leave date to the last ad hoc day "
        f"(children who had a plan, or nothing booked for {rules.IDLE_DAYS} days), or removed when it is before a "
        "booked session. Lists only, unless --confirm with ADHOC_LEAVE_DATES=live")


def add_args(parser: argparse.ArgumentParser) -> None:
    from .runner import MAX_CHANGES

    parser.add_argument("--confirm", action="store_true", help="Make the changes (needs ADHOC_LEAVE_DATES=live)")
    parser.add_argument("--max-changes", type=int, default=MAX_CHANGES,
                        help=f"Change nothing when more children than this need it (default {MAX_CHANGES})")


def handle(args: argparse.Namespace):
    from actions.registry import lookup
    from core.client import GraphQLClient
    from core.logging_setup import configure_logging
    from core.rest_client import RestClient
    from integrations import slack

    from . import runner

    if args.confirm and not runner.live():
        print("ADHOC_LEAVE_DATES is not live; nothing done", file=sys.stderr)
        raise SystemExit(1)
    configure_logging()
    famly = runner.Famly(GraphQLClient(), RestClient(), lookup.operations_deals)
    result = runner.locked(lambda: runner.run(famly, confirm=args.confirm, post=slack.post_notice,
                                              max_changes=args.max_changes))
    if result is None:
        print("adhoc-leave-dates: another run holds the lock; nothing done", file=sys.stderr)
        raise SystemExit(1)
    for line in result.pop("lines"):
        print(line, file=sys.stderr)                  # names: terminal only
    if result.get("stopped") or result["failed"]:
        print(result, file=sys.stderr)
        raise SystemExit(1)
    return result
