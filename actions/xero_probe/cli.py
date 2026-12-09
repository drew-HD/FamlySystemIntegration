"""xero-probe, famly-invoice-probe: step 1 of the Famly -> Xero sync. See runner.py."""

import argparse
import sys
from datetime import date

from core import xero

from . import runner


class Probe:
    NAME = "xero-probe"
    HELP = "Read-only: per nursery, check the Xero connection reaches the right company, its scopes and accounts 1000/1010/7000/7100"

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        pass

    @staticmethod
    def handle(args: argparse.Namespace):
        return runner.xero_probe(xero.XeroClient)


class InvoiceProbe:
    NAME = "famly-invoice-probe"
    HELP = "Read-only: tally one site's Famly invoice line shapes (types, months, children) for the Xero account rules"

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--site", required=True, choices=runner.SITES)
        parser.add_argument("--limit", type=int, default=50, help="At most N bill payers read (default 50)")
        parser.add_argument("--since", type=date.fromisoformat, default=None,
                            help="Only invoices dated on/after this day (default 60 days ago)")

    @staticmethod
    def handle(args: argparse.Namespace):
        from actions.pull_roster.runner import fetch_bill_payers
        from core.rest_client import RestClient
        from integrations import catalogue

        entry = catalogue.load_sites().get(args.site)
        institution_id = entry.get("institutionId") if isinstance(entry, dict) else None
        if not institution_id:
            print(f"Refused: no institution id for {args.site} in the catalogue", file=sys.stderr)
            raise SystemExit(3)
        payers = [bp.id for bp in fetch_bill_payers([institution_id]) if bp.id]
        return runner.famly_invoice_probe(args.site, RestClient(), payers, institution_id,
                                          limit=args.limit, since=args.since)
