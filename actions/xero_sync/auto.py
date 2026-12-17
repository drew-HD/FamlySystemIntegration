"""xero-sync-run: keep Xero in step with Famly from Famly's webhooks, plus a nightly reconcile (Drew 2026-12-14).

Famly's BillpayerEvent and InvoiceEvent webhooks are already queued in var/famly_sync.sqlite3 (famly_webhook) with
their site. Per site: when such an event arrived after the site's mark (sync_marks in var/xero_sync.sqlite3), run the
usual contacts sync and then the invoice sync for that site (runs.py, the same code as the manual commands); the
mark (the famly_events rowid, so an event in the same second is never lost) moves to the newest event seen at the
start only after both finished, so a failed run is tried again.
Payment events are ignored (payments are a later step).

--all (the nightly cron) runs every site whether or not events arrived, and lists once in Slack the BP codes whose
Famly bill payer is gone, then (XERO_CONTACT_ARCHIVE=on, only after both syncs finished) archives the Xero contacts
of inactive families (archive.py; a failure there is posted once and never holds the mark back). Bill payers whose Xero contact is
missing are already held by the contacts sync (code_contact_missing), also posted once.

Live needs --confirm, XERO_SYNC_MODE=live and XERO_AUTO_SYNC=on (default off: a quiet no-op, for the cron).
Slack: the syncs post only new holds; a failed site is posted once until it works again. Logs: counts only.
"""

import logging
import os
import sys

from core import xero

from . import archive, contacts, invoices, runs, store

logger = logging.getLogger(__name__)
EVENT_TYPES = ("BillpayerEvent", "InvoiceEvent")
QUIET_CONTACTS = {contacts.LINKED_OK, contacts.SHARED, contacts.LINKED_ARCHIVED}
QUIET_INVOICES = {invoices.ALREADY, invoices.SKIPPED}
GONE, FAILED, ARCHIVE_FAILED = "gone:", "failed:", "archive_failed:"


def auto_enabled() -> bool:
    return os.environ.get("XERO_AUTO_SYNC", "off").strip().lower() == "on"


def newest_event(site: str, events_path=None) -> int:
    """rowid of the newest bill payer or invoice webhook for this site (0 when none)."""
    from actions.famly_webhook import store as events
    marks = ", ".join("?" for _ in EVENT_TYPES)
    with events.connect(events_path) as conn:
        row = conn.execute(f"SELECT MAX(rowid) FROM famly_events WHERE site = ? AND object_type IN ({marks})",
                           (site.lower(), *EVENT_TYPES)).fetchone()
    return row[0] or 0


def reconcile(site: str, payer_ids: set, post, store_path=None, live: bool = True) -> list[str]:
    """BP codes of this site whose Famly bill payer no longer exists: posted once each, re-posted if they return
    (a dry run only counts them)."""
    gone = [r for r in store.all_rows(store_path)
            if r["site"] == site and r.get("code") and r["bill_payer_id"] not in payer_ids]
    if not live:
        return [r["code"] for r in gone]
    keys = {GONE + r["bill_payer_id"] for r in gone}
    store.clear_flags(site, GONE, keys, store_path)
    new = [r for r in gone if store.new_flag(GONE + r["bill_payer_id"], site, store_path)]
    if new:
        post(f"Xero sync ({site}): {len(new)} bill payer(s) no longer in Famly; their Xero contacts are "
             + ("archived once nothing is owed" if archive.enabled() else "left as they are") + ":\n"
             + "\n".join(f"- {r['code']} (Famly {r['bill_payer_id']})" for r in new[:30]))
    return [r["code"] for r in gone]


def sync_site(site: str, run_all: bool, live: bool, gql, rest, post, ask, store_path=None, events_path=None) -> dict:
    """One site: due or not, then contacts, invoices, the mark and (--all) the reconcile. Returns its summary."""
    newest = newest_event(site, events_path)
    mark = store.get_mark(site, store_path)
    if not run_all and not (newest and newest > mark):
        return {"due": False}
    out = {"due": True, "contacts_rows": [], "invoice_rows": [], "journals": []}
    try:
        c = runs.contacts_site(site, gql, live, post)
    except Exception as exc:  # noqa: BLE001 - e.g. a Famly read error: this site fails, the others still run
        c = runs.SiteResult(summary=f"failed: {type(exc).__name__}")
    out["contacts"], out["contacts_rows"] = c.summary, c.rows
    i = None
    if c.ok:
        try:
            i = runs.invoices_site(site, gql, rest, live, post, ask)
        except Exception as exc:  # noqa: BLE001 - as above (the type only: a message may carry data)
            i = runs.SiteResult(summary=f"failed: {type(exc).__name__}")
    if i is not None:
        out["invoices"], out["invoice_rows"], out["journals"] = i.summary, i.rows, i.journals
    ok = c.ok and i is not None and i.ok
    if live:
        if ok:
            store.clear_flags(site, FAILED, set(), store_path)
            if newest:
                store.set_mark(site, newest, store_path)
        elif store.new_flag(FAILED + site, site, store_path):
            post(f"Xero sync ({site}): the automatic run failed and will retry every few minutes; "
                 f"contacts: {c.summary}; invoices: {i.summary if i else 'not run'}")
    if run_all and c.ok:
        out["gone_codes"] = len(reconcile(site, c.payer_ids or set(), post, store_path, live))
    if run_all and ok and archive.enabled():
        _archive(site, live, gql, post, out, store_path)
    return out


def _archive(site: str, live: bool, gql, post, out: dict, store_path) -> None:
    try:
        a = runs.archive_site(site, gql, live, post, cap=archive.NIGHTLY_CAP)
    except Exception as exc:  # noqa: BLE001 - as in sync_site: the type only
        a = runs.SiteResult(summary=f"failed: {type(exc).__name__}")
    out["archive"], out["archive_rows"] = a.summary, a.rows
    if not live:
        return
    if a.ok:
        store.clear_flags(site, ARCHIVE_FAILED, set(), store_path)
    elif store.new_flag(ARCHIVE_FAILED + site, site, store_path):
        post(f"Xero contacts ({site}): the nightly archiving failed and will try again tomorrow: {a.summary}")


def handle(site: str | None, run_all: bool, confirm: bool, events_path=None):
    from actions.pull_roster.runner import _public_client
    from core.rest_client import RestClient
    from core.worker_loop import file_lock
    from integrations.slack import post_xero_decision, post_xero_notice
    from .cli import LOCK

    if confirm and contacts.sync_mode() != "live":
        print("Refused: --confirm needs XERO_SYNC_MODE=live", file=sys.stderr)
        raise SystemExit(3)
    if confirm and not auto_enabled():
        return {"mode": "off", "note": "XERO_AUTO_SYNC is not on: nothing run"}
    live = bool(confirm)
    sites = [site] if site else list(xero.SITE_ORGS)
    summary, c_rows, i_rows, journals, a_rows = {}, [], [], [], []
    with file_lock(LOCK) as held:
        if not held:
            return {"mode": "live" if live else "dry", "note": "another xero sync run holds the lock: skipped"}
        gql, rest = _public_client(), RestClient()
        for s in sites:
            out = sync_site(s, run_all, live, gql, rest, post_xero_notice, post_xero_decision, events_path=events_path)
            c_rows += out.pop("contacts_rows", [])
            i_rows += out.pop("invoice_rows", [])
            journals += out.pop("journals", [])
            a_rows += out.pop("archive_rows", [])
            summary[s] = out
    result = {"mode": "live" if live else "dry", "sites": summary}
    changed = (any(r.outcome not in QUIET_CONTACTS for r in c_rows)
               or any(r.outcome not in QUIET_INVOICES for r in i_rows) or journals)
    if c_rows and (not live or run_all or changed):  # a quiet 5-minute run leaves no CSV behind
        result["contacts_csv"] = str(contacts.write_csv(c_rows, live))
    if i_rows and (not live or run_all or changed):
        result["invoices_csv"] = str(invoices.write_csv(i_rows, journals, live))
    if a_rows:
        result["archive_csv"] = str(archive.write_csv(a_rows, live))
    logger.info("xero-sync-run mode=%s %s", result["mode"],
                {s: ("due" if v.get("due") else "idle") for s, v in summary.items()})
    return result
