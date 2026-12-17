"""xero-contacts-sync: Famly bill payers -> Xero contacts with BP codes. Dry unless --confirm. See contacts.py."""

import argparse
import sys
from pathlib import Path

from core import xero

from . import archive, contacts, invoices, runs

LOCK = Path("var/xero_sync.lock")


class ContactsSync:
    NAME = "xero-contacts-sync"
    HELP = ("Link every Famly bill payer to one Xero contact by BP code (create or link; never an email). "
            "Dry run unless --confirm (needs XERO_SYNC_MODE=live)")

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--site", choices=tuple(xero.SITE_ORGS), default=None, help="One nursery (default all)")
        parser.add_argument("--limit", type=int, default=None, help="At most N bill payers per site")
        parser.add_argument("--confirm", action="store_true", help="Write to Xero (needs XERO_SYNC_MODE=live)")

    @staticmethod
    def handle(args: argparse.Namespace):
        from actions.pull_roster.runner import _public_client
        from core.worker_loop import file_lock
        from integrations.slack import post_xero_notice

        live = _live_or_refuse(args.confirm)
        sites = [args.site] if args.site else list(xero.SITE_ORGS)
        rows, summary = [], {}
        with file_lock(LOCK) as held:
            if not held:
                print("Refused: another xero sync run holds the lock", file=sys.stderr)
                raise SystemExit(3)
            gql = _public_client()
            for site in sites:
                result = runs.contacts_site(site, gql, live, post_xero_notice, limit=args.limit)
                rows.extend(result.rows)
                summary[site] = result.summary
        path = contacts.write_csv(rows, live)
        return {"mode": "live" if live else "dry", "sites": summary, "csv": str(path)}


def _live_or_refuse(confirm: bool) -> bool:
    if confirm and contacts.sync_mode() != "live":
        print("Refused: --confirm needs XERO_SYNC_MODE=live", file=sys.stderr)
        raise SystemExit(3)
    return bool(confirm)


show_rejections = runs.show_rejections


class InvoicesSync:
    NAME = "xero-invoices-sync"
    HELP = ("Push Famly invoices (from 2026-12-01) to Xero as authorised, never-sent sales invoices, with the "
            "7102/7100 fee journals. Dry run unless --confirm (needs XERO_SYNC_MODE=live)")

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--site", choices=tuple(xero.SITE_ORGS), default=None, help="One nursery (default all)")
        parser.add_argument("--limit", type=int, default=None, help="At most N invoices per site")
        parser.add_argument("--confirm", action="store_true", help="Write to Xero (needs XERO_SYNC_MODE=live)")

    @staticmethod
    def handle(args: argparse.Namespace):
        from actions.pull_roster.runner import _public_client
        from core.rest_client import RestClient
        from core.worker_loop import file_lock
        from integrations.slack import post_xero_decision, post_xero_notice

        live = _live_or_refuse(args.confirm)
        sites = [args.site] if args.site else list(xero.SITE_ORGS)
        rows, journals, summary = [], [], {}
        with file_lock(LOCK) as held:
            if not held:
                print("Refused: another xero sync run holds the lock", file=sys.stderr)
                raise SystemExit(3)
            gql, rest = _public_client(), RestClient()
            for site in sites:
                result = runs.invoices_site(site, gql, rest, live, post_xero_notice, post_xero_decision,
                                            limit=args.limit)
                rows.extend(result.rows)
                journals.extend(result.journals)
                summary[site] = result.summary
        path = invoices.write_csv(rows, journals, live)
        return {"mode": "live" if live else "dry", "sites": summary, "csv": str(path)}


class ContactsArchive:
    NAME = "xero-contacts-archive"
    HELP = ("Archive the Xero contacts of families with no active or future child in Famly and nothing owed. "
            "Dry run unless --confirm (needs XERO_SYNC_MODE=live)")

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--site", choices=tuple(xero.SITE_ORGS), default=None, help="One nursery (default all)")
        parser.add_argument("--code", nargs="+", default=None, metavar="BP0001CW", help="Only these bill payer codes")
        parser.add_argument("--confirm", action="store_true", help="Write to Xero (needs XERO_SYNC_MODE=live)")

    @staticmethod
    def handle(args: argparse.Namespace):
        from actions.pull_roster.runner import _public_client
        from core.worker_loop import file_lock
        from integrations.slack import post_xero_notice

        live = _live_or_refuse(args.confirm)
        sites = [args.site] if args.site else list(xero.SITE_ORGS)
        codes = {c.strip().upper() for c in args.code} if args.code else None
        if codes:
            known = archive.known_codes()
            wrong = sorted(c for c in codes if known.get(c) not in sites)
            if wrong:
                print(f"Refused: no such bill payer code here: {', '.join(wrong)}", file=sys.stderr)
                raise SystemExit(3)
            sites = [s for s in sites if s in {known[c] for c in codes}]
        rows, summary = [], {}
        with file_lock(LOCK) as held:
            if not held:
                print("Refused: another xero sync run holds the lock", file=sys.stderr)
                raise SystemExit(3)
            gql = _public_client()
            for site in sites:
                result = runs.archive_site(site, gql, live, post_xero_notice, codes=codes)
                rows.extend(result.rows)
                summary[site] = result.summary
        out = {"mode": "live" if live else "dry", "sites": summary, "csv": str(archive.write_csv(rows, live))}
        if codes:
            found = {c for r in rows for c in r.code.split(";")}
            out["codes"] = {r.code: r.outcome + (f" ({r.note})" if r.note else "") for r in rows}
            out["not_inactive"] = sorted(codes - found)
        return out


class AutoSync:
    NAME = "xero-sync-run"
    HELP = ("Contacts then invoices sync for each site with new Famly bill payer or invoice webhooks (--all: every "
            "site, plus the reconcile list; the nightly). Dry run unless --confirm (needs XERO_SYNC_MODE=live and "
            "XERO_AUTO_SYNC=on)")

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--site", choices=tuple(xero.SITE_ORGS), default=None, help="One nursery (default all)")
        parser.add_argument("--all", action="store_true", help="Run every chosen site, events or not, + reconcile")
        parser.add_argument("--confirm", action="store_true", help="Write to Xero")

    @staticmethod
    def handle(args: argparse.Namespace):
        from . import auto
        return auto.handle(site=args.site, run_all=args.all, confirm=args.confirm)
