"""hubspot-bp-code-sync: BP code -> `famly_bill_payer_code` on the HubSpot contact with the Bill Payer label.
Dry run unless --confirm. Backfill and nightly cron. See runner.py."""

import argparse
import sys
from pathlib import Path

from core.logging_setup import configure_logging

NAME = "hubspot-bp-code-sync"
HELP = ("Put each Famly bill payer's BP code on the HubSpot contact holding the Bill Payer label "
        "(famly_bill_payer_code; empty only, never overwritten). Dry run unless --confirm; CSV in reports/")
LOCK = Path("var/hubspot_bp_code.lock")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--confirm", action="store_true", help="Write: one PATCH per contact, never retried")


def payer_children(gql, sites=None, emails=None) -> dict:
    """{bill payer id: [child ids]} for every site; each payer's email goes into `emails` (memory only). Raises if any site cannot be read (nothing is written then:
    a missing site would wrongly list its payers as not in Famly)."""
    from actions.xero_sync import contacts
    from core import xero
    from integrations import catalogue

    out = {}
    for site in sites or list(xero.SITE_ORGS):
        entry = catalogue.load_sites().get(site)
        site_id = entry.get("institutionId") if isinstance(entry, dict) else None
        if not site_id:
            raise RuntimeError(f"no Famly institution id for {site}")
        for payer in contacts.read_bill_payers(gql, site_id):
            out[payer.id] = list(payer.child_ids)
            if emails is not None:
                emails[payer.id] = payer.email
    return out


def handle(args: argparse.Namespace):
    from actions.pull_roster.runner import _public_client
    from actions.registry.lookup import operations_deals
    from core.hubspot import HubSpotClient, HubSpotDealWriter
    from core.worker_loop import file_lock

    from . import runner

    configure_logging()
    with file_lock(LOCK) as held:
        if not held:
            print("Refused: another hubspot-bp-code-sync run holds the lock", file=sys.stderr)
            raise SystemExit(3)
        hubspot = HubSpotDealWriter() if args.confirm else HubSpotClient()
        emails: dict = {}
        children = payer_children(_public_client(), emails=emails)
        return runner.run(hubspot, children, operations_deals, confirm=args.confirm, payer_emails=emails)
