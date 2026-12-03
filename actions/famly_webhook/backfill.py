"""famly-sync-backfill: a one-off run of the Famly -> HubSpot sync for every active Famly child (Drew 2026-12-03).

Children: every site's children, active today (a site relation that has started and not ended), minus those
carrying their site's "Ad Hoc Only" tag (an unreadable tag = the child is listed as an error, never guessed).
Each child goes through the SAME functions as the live sync (child_sync.sync_child, then
contact_sync.sync_child_contacts for all its contacts): same deal match, parental filter, siblings, blanks.

  * Dry unless --confirm (live = one PATCH per deal / contact, never retried).
  * Never moves the Bill Payer label (Drew 2026-12-03): a label that would move is only listed.
  * No Slack: flags go to a throwaway collector and a throwaway flag store (the live sync's flags are untouched);
    the notes carry the codes (dob in patched fields, sibling_conflict, bp:several_famly_payers).
  * Holds the sync lock, so the cron cannot run alongside.
  * CSV reports/famly_sync_backfill[_dryrun]_<stamp>.csv: every row that is not a plain no-change. Ids, the child
    name (gitignored reports/ only), codes and HubSpot property NAMES; never a value, email or phone.
"""

import csv
import fcntl
import logging
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

from . import child_sync, contact_sync, store

logger = logging.getLogger(__name__)

REPORTS = Path(__file__).resolve().parents[2] / "reports"
FIELDS = ["child_id", "child_name", "deal_id", "contact_id", "kind", "status", "note"]
TAG_TITLE = "Ad Hoc Only"


def active_sites(child, today: str) -> list[str]:
    """Site ids where the child is enrolled today (first day on or before today; no last day, or not passed)."""
    return [site for site, first, last in child.relations
            if site and first and first <= today and (not last or last >= today)]


class AdhocTags:
    """The site's live "Ad Hoc Only" tag (cached per site) and a child's tags (GET only)."""

    def __init__(self, rest):
        self.rest = rest
        self._by_site: dict = {}

    def site_tag(self, site_id: str) -> str | None:
        """The one live tag id; None when the site has none. Raises when there are several (never guessed)."""
        if site_id not in self._by_site:
            rows = self.rest.get("/v2/tags", params={"institutionId": site_id})
            live = [t for t in (rows if isinstance(rows, list) else []) if isinstance(t, dict)
                    and t.get("title") == TAG_TITLE and not t.get("deletedAt") and t.get("tagId")
                    and t.get("institutionId") == site_id]
            if len(live) > 1:
                raise ValueError("several_adhoc_tags")
            self._by_site[site_id] = str(live[0]["tagId"]) if live else None
        return self._by_site[site_id]

    def child_tags(self, child_id: str) -> set:
        summary = self.rest.get(f"/v2/children/{child_id}/summary")
        if not isinstance(summary, dict) or not isinstance(summary.get("tags"), list):
            raise ValueError("adhoc_tag_read_failed")   # an unreadable summary is never taken as "no tags"
        return {str(t.get("tagId")) for t in summary["tags"] if isinstance(t, dict) and t.get("tagId")}


def select(children: dict, tags: AdhocTags, today: str) -> tuple[list, list]:
    """(children to sync, error rows). Ad Hoc Only children are left out without a row."""
    chosen, errors = [], []
    for child in children.values():
        sites = active_sites(child, today)
        if not sites:
            continue
        try:
            site_tags = {tags.site_tag(s) for s in sites} - {None}
            adhoc = bool(site_tags) and bool(site_tags & tags.child_tags(child.id))
        except Exception as exc:  # noqa: BLE001 - never guess whether a child is ad hoc only
            code = str(exc) if str(exc) == "several_adhoc_tags" else "adhoc_tag_read_failed"
            errors.append(_row(child.id, child.full_name, "", "", "selection", store.FAILED, code))
            continue
        if not adhoc:
            chosen.append(child)
    return chosen, errors


def _row(child_id, name, deal_id, contact_id, kind, status, note) -> dict:
    return dict(zip(FIELDS, (child_id, name, deal_id, contact_id, kind, status, note)))


def _plain(status: str, note: str) -> tuple[str, str]:
    """The backfill's own wording: a dry result is `would_patch` (or no change)."""
    if status == store.DRY_CHECKED:
        note = note[len(store.DRY_NOTE_PREFIX):] if note.startswith(store.DRY_NOTE_PREFIX) else note
        return ("done" if note.startswith("no_change") else "would_patch"), note
    return status, note


def _quiet(status: str, note: str) -> bool:
    return status == store.DONE and note.strip() == "no_change"


def sync_one(child, mode, gql, hubspot, registry_deals, scan_payers, post, flag_store, blanks) -> list[dict]:
    rows = []
    found: dict = {}
    status, note = _plain(*child_sync.sync_child(child.id, mode, gql, hubspot, registry_deals, post,
                                                 blanks["child"], found=found))
    name, deal_id = found.get("name") or child.full_name, found.get("deal_id", "")
    if not _quiet(status, note):
        rows.append(_row(child.id, name, deal_id, "", "child", status, note))
    if "deal_id" not in found:
        return rows   # no deal (skipped/failed above): the contacts would give the same answer
    contact_ids = [c.id for c in child.contacts if c.id]
    if not contact_ids:
        rows.append(_row(child.id, name, deal_id, "", "contact", store.SKIPPED, "no_famly_contacts"))
        return rows
    results = contact_sync.sync_child_contacts(child.id, contact_ids, mode, gql, hubspot, registry_deals,
                                               scan_payers, post, flag_store, blanks["contact"], move_label=False)
    payer = ""
    for contact_id, (c_status, c_note) in results.items():
        c_note, _, payer_code = c_note.partition(" bp:")
        payer = payer or payer_code
        c_status, c_note = _plain(c_status, c_note)
        if not _quiet(c_status, c_note):
            rows.append(_row(child.id, name, deal_id, contact_id, "contact", c_status, c_note))
    if payer and payer != "bill_payer_label_ok":
        payer_status = store.SKIPPED if payer == contact_sync.PAYER_WOULD_MOVE else "flag"
        rows.append(_row(child.id, name, deal_id, "", "bill_payer", payer_status,
                         "label_not_moved" if payer == contact_sync.PAYER_WOULD_MOVE else payer))
    return rows


def run(confirm: bool = False, limit: int | None = None, gql=None, hubspot=None, rest=None, registry_deals=None,
        scan_payers=None, site_ids=None, children=None, store_path=None, out_dir: Path = REPORTS,
        today: str | None = None, blanks: dict | None = None) -> dict:
    mode = "live" if confirm else "dry"
    lock_path = Path(store_path or store.store_path()).with_name(child_sync.LOCK_NAME)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"mode": mode, "locked": True}
        with tempfile.TemporaryDirectory() as tmp:
            return _run(mode, limit, gql, hubspot, rest, registry_deals, scan_payers, site_ids, children,
                        Path(tmp) / "flags.sqlite3", out_dir, today or date.today().isoformat(),
                        blanks or {"child": child_sync.BLANKS_CSV, "contact": contact_sync.BLANKS_CSV})


def _run(mode, limit, gql, hubspot, rest, registry_deals, scan_payers, site_ids, children, flag_store, out_dir,
         today, blanks) -> dict:
    if gql is None:
        from integrations.child_lookup import _public_client
        gql = _public_client(timeout=30)
    if hubspot is None:
        from core.hubspot import HubSpotDealWriter
        hubspot = HubSpotDealWriter()
    if rest is None:
        from actions.onboard_audit.runner import ReadOnlyRest
        from core.rest_client import RestClient
        rest = ReadOnlyRest(RestClient())
    if registry_deals is None:
        from actions.registry.lookup import operations_deals as registry_deals
    if scan_payers is None:
        from actions.onboard_dry_run.famly_reads import FamlyReads
        reads, cache = FamlyReads(client=gql), {}

        def scan_payers(site_id):
            if site_id not in cache:
                cache[site_id] = reads.bill_payers(site_id)
            return cache[site_id]
    if children is None:
        from actions.onboard_audit.runner import fetch_children
        if site_ids is None:
            from actions.urn_lookup import runner as urn_runner
            site_ids = urn_runner._all_institution_ids()
        children = fetch_children(gql, site_ids)

    def post(_text):   # no Slack from the backfill (Drew 2026-12-03): the CSV notes carry the codes
        return None

    chosen, rows = select(children, AdhocTags(rest), today)
    chosen.sort(key=lambda c: c.id)
    if limit:
        chosen = chosen[:limit]
    for n, child in enumerate(chosen, 1):
        try:
            rows += sync_one(child, mode, gql, hubspot, registry_deals, scan_payers, post, flag_store, blanks)
        except Exception as exc:  # noqa: BLE001 - one child never stops the backfill
            logger.warning("FAMLY BACKFILL child=%s failed (%s)", child.id, type(exc).__name__)
            rows.append(_row(child.id, child.full_name, "", "", "child", store.FAILED, "backfill_error"))
        if n % 25 == 0:
            logger.info("FAMLY BACKFILL %d/%d children", n, len(chosen))

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"famly_sync_backfill{'' if mode == 'live' else '_dryrun'}_{stamp}.csv"
    with open(out, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    counts: dict = {}
    for row in rows:
        key = f"{row['kind']}.{row['status']}"
        counts[key] = counts.get(key, 0) + 1
    return {"mode": mode, "children": len(chosen), "rows": len(rows), "csv": str(out), **counts}
