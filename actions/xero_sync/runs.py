"""One site's contacts sync and invoice sync, shared by the manual commands (cli.py) and xero-sync-run (auto.py).

The caller holds the xero sync file lock. Each function returns the site's rows plus a summary entry (a dict of
outcome counts, or a "failed: ..." / "refused: ..." string). Names may reach a terminal only (cli), never logs.
"""

import sys
from collections import Counter
from dataclasses import dataclass, field

from core import xero

from . import archive, contacts, invoices


@dataclass
class SiteResult:
    rows: list = field(default_factory=list)
    journals: list = field(default_factory=list)
    summary: object = None
    payer_ids: set | None = None   # the site's Famly bill payer ids (contacts run only), for the reconcile

    @property
    def ok(self) -> bool:
        return isinstance(self.summary, dict)


def _site_id(site: str):
    from integrations import catalogue
    entry = catalogue.load_sites().get(site)
    return entry.get("institutionId") if isinstance(entry, dict) else None


def active_children(site_id: str, gql) -> set:
    """Ids of the site's children active today or later (a malformed list raises)."""
    from actions.pull_roster.runner import fetch_children_and_contacts
    try:
        children, _ = fetch_children_and_contacts([site_id], client=gql, time_range=archive.today_onwards(),
                                                  strict=True)
    except ValueError as exc:
        raise xero.XeroError(str(exc)) from None
    return {c.id for c in children if c.id}


def archive_site(site: str, gql, live: bool, post, codes: set | None = None, cap: int | None = None) -> SiteResult:
    site_id = _site_id(site)
    if not site_id:
        return SiteResult(summary="refused: no institution id")
    try:
        rows = archive.run_site(site, contacts.read_bill_payers(gql, site_id, strict=True),
                                active_children(site_id, gql),
                                xero.XeroClient(site), live, post, codes=codes, cap=cap)
    except (xero.XeroError, xero.XeroConfigError) as exc:
        return SiteResult(summary=f"failed: {exc}")
    return SiteResult(rows=rows, summary=dict(Counter(r.outcome for r in rows)))


def contacts_site(site: str, gql, live: bool, post, limit: int | None = None) -> SiteResult:
    from actions.onboard_dry_run.urn import SITE_URN_CODES
    from actions.pull_roster.runner import fetch_children_and_contacts
    site_id, suffix = _site_id(site), SITE_URN_CODES.get(site)
    if not site_id or not suffix:
        return SiteResult(summary="refused: no institution id or URN site code")
    try:
        children, _ = fetch_children_and_contacts([site_id], client=gql)
        payers = contacts.read_bill_payers(gql, site_id)
        urns = {c.id: c.external_id for c in children if c.id}
        rows = contacts.run_site(site, suffix, payers, urns, xero.XeroClient(site), live, post, limit=limit,
                                 active_children=lambda: active_children(site_id, gql))
    except (xero.XeroError, xero.XeroConfigError) as exc:
        show_rejections(site)
        return SiteResult(summary=f"failed: {exc}")
    show_rejections(site)
    return SiteResult(rows=rows, summary=dict(Counter(r.outcome for r in rows)), payer_ids={p.id for p in payers})


def invoices_site(site: str, gql, rest, live: bool, post, ask, limit: int | None = None) -> SiteResult:
    from actions.pull_roster.runner import fetch_children_and_contacts
    site_id = _site_id(site)
    if not site_id:
        return SiteResult(summary="refused: no institution id")
    run = None
    try:
        children, _ = fetch_children_and_contacts([site_id], client=gql)
        urns = {c.id: c.external_id for c in children if c.id}
        payers = contacts.read_bill_payers(gql, site_id)
        famly_invoices = invoices.read_invoices(rest, site_id, [p.id for p in payers])
        run = invoices.run_site(site, famly_invoices, urns, xero.XeroClient(site), live, post, limit=limit, ask=ask)
    except (xero.XeroError, xero.XeroConfigError) as exc:
        return SiteResult(summary=f"failed: {exc}")
    finally:
        if run is not None and run.rejections and sys.stdout.isatty():
            for what, messages in run.rejections:
                print(f"{site}: Xero rejected {what}: {'; '.join(messages) or 'no message'}")
    summary = dict(Counter(r.outcome for r in run.rows))
    summary["journals"] = len(run.journal_rows)
    return SiteResult(rows=run.rows, journals=[f"{site} {j}" for j in run.journal_rows], summary=summary)


def show_rejections(site: str) -> None:
    """Xero's reason for each rejected write, on an interactive terminal only (names allowed there; never logs,
    so nothing when run by a service)."""
    if not contacts.rejections or not sys.stdout.isatty():
        return
    for payer, messages in contacts.rejections:
        print(f"{site}: Xero rejected {payer.name} (Famly {payer.id}): {'; '.join(messages) or 'no message'}")
