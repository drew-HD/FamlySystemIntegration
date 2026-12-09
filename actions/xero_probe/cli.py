"""xero-auth, xero-probe, famly-invoice-probe: step 1 of the Famly -> Xero sync. See runner.py."""

import argparse
import secrets
import sys
from datetime import date
from urllib.parse import parse_qs, urlparse

from core import xero

from . import runner


def _fail(exc: Exception) -> None:
    print(f"Xero error: {exc}", file=sys.stderr)
    raise SystemExit(1) from None


class Auth:
    NAME = "xero-auth"
    HELP = "One-time Xero consent: prints a link, then reads back the redirected URL and stores the tokens in var/"

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        pass

    @staticmethod
    def handle(args: argparse.Namespace):
        cfg = xero.settings()
        state = secrets.token_urlsafe(16)
        print("1. Open this link, sign in to Xero and tick HD City Ltd, HD Westminster Ltd and HD Southwark Ltd:")
        print(xero.authorize_url(cfg, state))
        print("2. Paste the whole address the browser lands on (it may show an error page; that is fine):")
        query = parse_qs(urlparse(input("> ").strip()).query)
        if query.get("state", [""])[0] != state:
            print("Refused: the state in that address does not match this run", file=sys.stderr)
            raise SystemExit(3)
        code = query.get("code", [""])[0]
        if not code:
            print("Refused: no code in that address", file=sys.stderr)
            raise SystemExit(3)
        try:
            xero.exchange_code(code, cfg=cfg)
        except xero.XeroError as exc:
            _fail(exc)
        return {"stored": str(xero.token_path())}


class Probe:
    NAME = "xero-probe"
    HELP = "Read-only: list connected Xero organisations, resolve the three nurseries and check accounts 1000/1010/7000/7100"

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        pass

    @staticmethod
    def handle(args: argparse.Namespace):
        try:
            return runner.xero_probe(xero.XeroClient())
        except xero.XeroError as exc:
            _fail(exc)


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
