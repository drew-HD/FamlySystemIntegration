"""xero-contacts-sync: Famly bill payers -> Xero contacts with BP codes. Dry unless --confirm. See contacts.py."""

import argparse
import sys
from collections import Counter
from pathlib import Path

from core import xero

from . import contacts, invoices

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
        from actions.onboard_dry_run.urn import SITE_URN_CODES
        from actions.pull_roster.runner import _public_client, fetch_children_and_contacts
        from core.worker_loop import file_lock
        from integrations import catalogue
        from integrations.slack import post_xero_notice

        if args.confirm and contacts.sync_mode() != "live":
            print("Refused: --confirm needs XERO_SYNC_MODE=live", file=sys.stderr)
            raise SystemExit(3)
        live = bool(args.confirm)
        sites = [args.site] if args.site else list(xero.SITE_ORGS)
        rows, summary = [], {}
        with file_lock(LOCK) as held:
            if not held:
                print("Refused: another xero sync run holds the lock", file=sys.stderr)
                raise SystemExit(3)
            gql = _public_client()
            for site in sites:
                entry = catalogue.load_sites().get(site)
                site_id = entry.get("institutionId") if isinstance(entry, dict) else None
                suffix = SITE_URN_CODES.get(site)
                if not site_id or not suffix:
                    summary[site] = "refused: no institution id or URN site code"
                    continue
                try:
                    children, _ = fetch_children_and_contacts([site_id], client=gql)
                    payers = contacts.read_bill_payers(gql, site_id)
                    urns = {c.id: c.external_id for c in children if c.id}
                    site_rows = contacts.run_site(site, suffix, payers, urns, xero.XeroClient(site), live,
                                                  post_xero_notice, limit=args.limit)
                except (xero.XeroError, xero.XeroConfigError) as exc:
                    summary[site] = f"failed: {exc}"
                    show_rejections(site)
                    continue
                show_rejections(site)
                rows.extend(site_rows)
                summary[site] = dict(Counter(r.outcome for r in site_rows))
        path = contacts.write_csv(rows, live)
        return {"mode": "live" if live else "dry", "sites": summary, "csv": str(path)}


def show_rejections(site: str) -> None:
    """Xero's reason for each rejected write, on an interactive terminal only (names allowed there; never logs,
    so nothing when run by a service)."""
    if not contacts.rejections or not sys.stdout.isatty():
        return
    for payer, messages in contacts.rejections:
        print(f"{site}: Xero rejected {payer.name} (Famly {payer.id}): {'; '.join(messages) or 'no message'}")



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
        from actions.pull_roster.runner import _public_client, fetch_children_and_contacts
        from core.rest_client import RestClient
        from core.worker_loop import file_lock
        from integrations import catalogue
        from integrations.slack import post_xero_decision, post_xero_notice

        if args.confirm and contacts.sync_mode() != "live":
            print("Refused: --confirm needs XERO_SYNC_MODE=live", file=sys.stderr)
            raise SystemExit(3)
        live = bool(args.confirm)
        sites = [args.site] if args.site else list(xero.SITE_ORGS)
        rows, journals, summary = [], [], {}
        with file_lock(LOCK) as held:
            if not held:
                print("Refused: another xero sync run holds the lock", file=sys.stderr)
                raise SystemExit(3)
            gql, rest = _public_client(), RestClient()
            for site in sites:
                entry = catalogue.load_sites().get(site)
                site_id = entry.get("institutionId") if isinstance(entry, dict) else None
                if not site_id:
                    summary[site] = "refused: no institution id"
                    continue
                run = None
                try:
                    children, _ = fetch_children_and_contacts([site_id], client=gql)
                    urns = {c.id: c.external_id for c in children if c.id}
                    payers = contacts.read_bill_payers(gql, site_id)
                    famly_invoices = invoices.read_invoices(rest, site_id, [p.id for p in payers])
                    run = invoices.run_site(site, famly_invoices, urns, xero.XeroClient(site), live, post_xero_notice,
                                            limit=args.limit, ask=post_xero_decision)
                except (xero.XeroError, xero.XeroConfigError) as exc:
                    summary[site] = f"failed: {exc}"
                    continue
                finally:
                    if run is not None and run.rejections and sys.stdout.isatty():
                        for what, messages in run.rejections:
                            print(f"{site}: Xero rejected {what}: {'; '.join(messages) or 'no message'}")
                rows.extend(run.rows)
                journals.extend(f"{site} {j}" for j in run.journal_rows)
                summary[site] = dict(Counter(r.outcome for r in run.rows))
                summary[site]["journals"] = len(run.journal_rows)
        path = invoices.write_csv(rows, journals, live)
        return {"mode": "live" if live else "dry", "sites": summary, "csv": str(path)}
