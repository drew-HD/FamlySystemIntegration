"""plan-change-dry-run: read and check a deal's change of hours, funding reconfirmation and advanced fee extension.
Read-only: one HubSpot deal read and one Famly plans read per deal; no writes, no preview. See reader.py."""

import argparse

NAME = "plan-change-dry-run"
HELP = ("Read-only: check a deal's change of hours / funding reconfirmation / advanced fee extension and show the "
        "plan update a change of hours would ask for (ids, codes and dates only)")


def add_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--deal-id", help="One HubSpot deal id")
    group.add_argument("--file", metavar="PATH", help="One deal id per line; blank lines and # comments ignored")


def handle(args: argparse.Namespace):
    from actions.onboard.cli_phone_audit import read_ids
    from core.hubspot import HubSpotClient

    from . import reader

    ids = [args.deal_id] if args.deal_id else read_ids(args.file)
    hubspot = HubSpotClient()
    out = []
    for deal_id in ids:
        try:
            out.append(reader.read_deal(deal_id, hubspot))
        except Exception as exc:  # noqa: BLE001 - one bad deal must not stop the list; type only, no values
            out.append({"deal_id": str(deal_id), "error": type(exc).__name__})
    return out[0] if args.deal_id else out
