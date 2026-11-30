"""billing-setup-backfill: turn on automatic invoicing (MONTHLY, send automatically) for every bill
payer in every site. Dry run unless --confirm. Ids only; the CSV goes to reports/."""

import argparse
import csv
from datetime import datetime, timezone
from pathlib import Path

from core.client import GraphQLError, GraphQLHTTPError
from integrations import catalogue

from . import runner

NAME = "billing-setup-backfill"
HELP = ("Turn on automatic invoicing (MONTHLY, send invoices automatically) for every bill payer. "
        "Dry run unless --confirm; --ids for chosen payers only")
REPORTS = Path(__file__).resolve().parents[2] / "reports"


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--confirm", action="store_true", help="Send the update (otherwise only counts)")
    parser.add_argument("--ids", metavar="A,B", help="Only these bill payer ids (no site scan)")
    parser.add_argument("--sites", metavar="A,B", help="Only these site codes (default: every site)")
    parser.add_argument("--out", metavar="CSV", help="Report path (default reports/billing_setup_<time>.csv)")


def site_payers(public, sites: dict) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Payer ids per site code, and the sites that could not be read (error type)."""
    from actions.pull_roster.runner import fetch_bill_payers
    found, failed = {}, {}
    for code, entry in sites.items():
        institution_id = entry.get("institutionId") if isinstance(entry, dict) else None
        if not institution_id:
            failed[code] = "no_institution_id"
            continue
        try:
            found[code] = [r.id for r in fetch_bill_payers([institution_id], public) if r.id]
        except (GraphQLError, GraphQLHTTPError) as exc:
            failed[code] = type(exc).__name__
    return found, failed


def run(args, public, internal) -> int:
    if args.ids:
        per_site, failed = {"(given)": [i.strip() for i in args.ids.split(",") if i.strip()]}, {}
    else:
        sites = catalogue.load_sites()
        if args.sites:
            wanted = [c.strip().upper() for c in args.sites.split(",") if c.strip()]
            unknown = [c for c in wanted if c not in sites]
            if unknown:
                print(f"unknown site code(s): {', '.join(unknown)}")
                return 2
            sites = {c: sites[c] for c in wanted}
        per_site, failed = site_payers(public, sites)
    for code, ids in per_site.items():
        print(f"{code}: {len(ids)} bill payer(s)")
    for code, error in failed.items():
        print(f"{code}: NOT READ ({error})")
    all_ids = list(dict.fromkeys(i for ids in per_site.values() for i in ids))
    if not args.confirm:
        print(f"Dry run: {len(all_ids)} bill payer(s) would be set to {runner.SCHEDULE}, send automatically. "
              "Nothing sent; add --confirm.")
        return 0 if not failed else 1

    result = runner.enable(internal, all_ids)
    out = Path(args.out) if args.out else REPORTS / f"billing_setup_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    site_of = {i: code for code, ids in per_site.items() for i in ids}
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["site", "bill_payer_id", "outcome"])
        for outcome, ids in (("on", result.on), ("unconfirmed", result.unconfirmed), ("invalid_id", result.invalid)):
            for i in ids:
                writer.writerow([site_of.get(i, ""), i, outcome])
    print(f"On: {len(result.on)}; unconfirmed: {len(result.unconfirmed)}; invalid id: {len(result.invalid)}; "
          f"sites not read: {len(failed)}. Errors: {', '.join(sorted(set(result.errors))) or 'none'}. Report: {out}")
    return 0 if not (result.unconfirmed or result.invalid or failed) else 1


def handle(args: argparse.Namespace):
    from actions.pull_roster.runner import _public_client
    from core.client import GraphQLClient
    return run(args, None if args.ids else _public_client(), GraphQLClient() if args.confirm else None)
