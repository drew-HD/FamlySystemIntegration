"""xero-contacts-archive: archive the Xero contact of a family that is inactive in Famly (Drew 2026-12-17).

A contact the sync linked is archived only when BOTH hold:
  * inactive: every bill payer on it (its own and any that share it) is gone from Famly or has no child active today
    or later. A future starter counts as active.
  * nothing open: no unpaid or draft invoice or bill and no unused credit, overpayment or prepayment in Xero
    (`XeroClient.open_contact_ids`), and no held or unfinished Famly invoice in our store.
Any list that fails, is malformed or is empty stops the site: nothing is archived. The write is ContactStatus only.
The way back: contacts.py unarchives when a payer has an active child again, invoices.py before a new invoice.

Runs by hand (dry unless --confirm) and at the end of the nightly `xero-sync-run --all` (XERO_CONTACT_ARCHIVE=on),
which archives none when more than NIGHTLY_CAP are due at a site. Logs: ids and codes only; names may be in the
CSV (reports/, gitignored) and Slack.
"""

import csv
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from core import xero

from . import store

logger = logging.getLogger(__name__)

REPORTS = Path("reports")
NIGHTLY_CAP = 10
SUMMARY_LINES = 30

ARCHIVED, WOULD_ARCHIVE, ALREADY = "archived", "would_archive", "already_archived"
OPEN, SKIPPED, REJECTED, OVER_CAP = "not_settled", "skipped", "rejected", "over_nightly_cap"
CAP_FLAG, REJECTED_FLAG = "archive_cap:", "archive_rejected:"


def enabled() -> bool:
    return os.environ.get("XERO_CONTACT_ARCHIVE", "off").strip().lower() == "on"


def today_onwards() -> dict:
    """The Famly time range of children active today (London) or later."""
    return {"from": datetime.now(ZoneInfo("Europe/London")).date().isoformat(), "to": "2100-01-01"}


@dataclass
class Row:
    site: str
    code: str
    xero_contact_id: str
    outcome: str
    note: str = ""
    name: str = ""


def inactive_contacts(site: str, payers: list, active_children: set, store_path: Path | None = None) -> list[dict]:
    """[{contact_id, code, payer_ids, gone}] for this site's linked contacts whose every payer is inactive."""
    if not payers or not active_children:
        raise xero.XeroError(f"{site}: Famly listed no bill payers or no active children: nothing archived")
    listed = {p.id for p in payers}
    active = {p.id for p in payers if active_children & set(p.child_ids)}
    sharers: dict[str, set] = {}
    for r in store.shared_rows(store_path):
        sharers.setdefault(r["primary_bill_payer_id"], set()).add(r["bill_payer_id"])
    groups: dict[str, dict] = {}
    for r in store.all_rows(store_path):
        if r["site"] != site or not r.get("code") or not r.get("xero_contact_id"):
            continue
        g = groups.setdefault(r["xero_contact_id"], {"contact_id": r["xero_contact_id"], "codes": set(),
                                                     "payer_ids": set()})
        g["codes"].add(r["code"])
        g["payer_ids"] |= {r["bill_payer_id"]} | sharers.get(r["bill_payer_id"], set())
    return [dict(g, gone=bool(g["payer_ids"] - listed)) for g in groups.values() if not g["payer_ids"] & active]


def run_site(site: str, payers: list, active_children: set, client, live: bool, post: Callable[[str], object],
             codes: set | None = None, cap: int | None = None, store_path: Path | None = None) -> list[Row]:
    inactive = inactive_contacts(site, payers, active_children, store_path)
    if codes is not None:
        inactive = [g for g in inactive if g["codes"] & codes]
    if not inactive:
        return []
    unfinished = store.unfinished_invoice_payers(site, store_path)
    open_ids = client.open_contact_ids()
    by_id = {c.get("ContactID"): c for c in client.list_contacts()}
    rows, due = [], []
    for g in inactive:
        contact = by_id.get(g["contact_id"]) or {}
        row = Row(site, ";".join(sorted(g["codes"])), g["contact_id"], SKIPPED,
                  name=str(contact.get("Name") or "").strip())
        rows.append(row)
        if not contact:
            row.note = "contact_missing"
        elif contact.get("ContactStatus") == "ARCHIVED":
            row.outcome = ALREADY
        elif contact.get("ContactStatus") != "ACTIVE":
            row.note = "contact_status_unknown"
        elif str(contact.get("AccountNumber") or "").strip().upper() not in g["codes"]:
            row.note = "code_differs"  # recoded by hand: no longer surely this family's contact
        elif g["contact_id"] in open_ids:
            row.outcome, row.note = OPEN, "open_in_xero"
        elif g["payer_ids"] & unfinished:
            row.outcome, row.note = OPEN, "famly_invoice_unfinished"
        elif g["gone"] and "" in unfinished:  # it could be this payer's: Famly no longer lists their invoices
            row.outcome, row.note = OPEN, "held_invoice_without_payer"
        else:
            row.outcome = WOULD_ARCHIVE
            due.append(row)
    if cap is not None and len(due) > cap:
        for row in due:
            row.outcome = OVER_CAP
        if live and store.new_flag(CAP_FLAG + site, site, store_path):
            post(f"Xero contacts ({site}): {len(due)} contacts are due to be archived, more than the nightly limit of "
                 f"{cap}, so none were. Check `xero-contacts-archive --site {site}` and run it by hand.")
        return rows
    if live:
        if cap is not None:
            store.clear_flags(site, CAP_FLAG, set(), store_path)
        _archive(site, due, client, post, store_path)
    return rows


def _archive(site: str, due: list[Row], client, post, store_path) -> None:
    new_rejections = []
    try:
        for row in due:
            try:
                saved = client.save_contact({"ContactStatus": "ARCHIVED"}, row.xero_contact_id)
                done = saved.get("ContactStatus") == "ARCHIVED"
            except xero.XeroError as exc:
                if exc.status_code != 400:
                    raise
                done = False
            row.outcome = ARCHIVED if done else REJECTED
            logger.info("xero contacts: contact %s (%s) %s", row.xero_contact_id, row.code, row.outcome)
            if not done and store.new_flag(REJECTED_FLAG + row.xero_contact_id, site, store_path):
                new_rejections.append(row)
    finally:  # what was archived is told even if a later one stops the run
        for rows, text in (([r for r in due if r.outcome == ARCHIVED],
                            "archived (no active child in Famly, nothing owed)"),
                           (new_rejections, "could not be archived (Xero refused): do it by hand")):
            if rows:
                more = len(rows) - SUMMARY_LINES
                post(f"Xero contacts ({site}): {len(rows)} {text}:\n"
                     + "\n".join(f"- {r.name or 'no name'} ({r.code})" for r in rows[:SUMMARY_LINES])
                     + (f"\n... and {more} more (see the latest reports/xero_archive_live_*.csv)" if more > 0 else ""))


def known_codes(store_path: Path | None = None) -> dict[str, str]:
    """{BP code: site} of every code given."""
    return {r["code"]: r["site"] for r in store.all_rows(store_path) if r.get("code")}


def write_csv(rows: list[Row], live: bool) -> Path:
    REPORTS.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = REPORTS / f"xero_archive_{'live' if live else 'dryrun'}_{stamp}.csv"
    with open(path, "w", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(["site", "code", "name", "xero_contact_id", "outcome", "note"])
        for r in rows:
            w.writerow([r.site, r.code, r.name, r.xero_contact_id, r.outcome, r.note])
    return path
