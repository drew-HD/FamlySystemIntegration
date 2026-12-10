"""adhoc-requests: post new ad hoc purchase requests from Famly to Slack, edit them when resolved; --digest lists
the ones still pending. Read-only against Famly. Needs ADHOC_REQUEST_NOTIFY=on."""

import argparse

NAME = "adhoc-requests"
HELP = ("Post new pending ad hoc requests (Famly purchases) to Slack and update them once approved or rejected; "
        "--digest posts the list still pending; --baseline records the current ones without posting. "
        "Needs ADHOC_REQUEST_NOTIFY=on")


def add_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--digest", action="store_true", help="Post one message listing every request still pending")
    group.add_argument("--baseline", action="store_true", help="Record current pending requests without posting")


def handle(args: argparse.Namespace):
    from core.client import GraphQLClient
    from core.logging_setup import configure_logging

    from . import runner, store

    if not runner.enabled():
        print("ADHOC_REQUEST_NOTIFY is not on; nothing done")
        return 0
    configure_logging()
    client, notifier = GraphQLClient(), runner.SlackNotifier()
    if args.digest:
        result = runner.locked(lambda: runner.run_digest(client, notifier))
        if result is None:
            print("adhoc-requests: another run holds the lock; nothing done")
            return 0
        return {"digest": result}
    result = runner.locked(lambda: runner.run_pass(client, notifier, baseline=args.baseline))
    if result is None:
        print("adhoc-requests: another run holds the lock; nothing done")
        return 0
    return {"pass": result, "store": store.counts()}
