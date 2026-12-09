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


class BillPayerRefProbe:
    NAME = "famly-bill-payer-ref-probe"
    HELP = ("Famly bill payer externalId probe on ONE bill payer whose children are all test children "
            "(read; echo = one full-record update changing only externalId, needs --confirm)")

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        from . import bp_ref
        parser.add_argument("--step", action="append", choices=bp_ref.STEPS, required=True)
        parser.add_argument("--confirm", action="store_true", help=f"Required for echo ({bp_ref.MAX_WRITES} write)")
        parser.add_argument("--site", required=True, choices=runner.SITES)
        parser.add_argument("--bill-payer-id", required=True)

    @staticmethod
    def handle(args: argparse.Namespace):
        from actions.pull_roster.runner import _public_client
        from core.rest_client import RestClient
        from integrations import catalogue

        from . import bp_ref
        entry = catalogue.load_sites().get(args.site)
        site_id = entry.get("institutionId") if isinstance(entry, dict) else None
        if not site_id:
            print(f"Refused: no institution id for {args.site} in the catalogue", file=sys.stderr)
            raise SystemExit(3)
        try:
            return bp_ref.run(args.step, args.confirm, site_id, args.bill_payer_id, _public_client(), RestClient())
        except bp_ref.ProbeRefused as exc:
            print(f"Refused: {exc}", file=sys.stderr)
            raise SystemExit(3) from None
