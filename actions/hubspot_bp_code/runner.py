"""hubspot-bp-code-sync (Drew 2026-12-11): put each Famly bill payer's BP code (var/xero_sync.sqlite3, made by
`xero-contacts-sync`) on the HubSpot contact holding the Bill Payer label, as `famly_bill_payer_code`, so Xero
invoices can be matched to the person. Contacts only, never deals. Backfill + nightly cron.

    * codes: every payer with its own code, plus shared payers (tax-free childcare duplicates) with the primary's;
    * payer -> its Famly children -> each child's operations deals (registry; never ad hoc, never a guess) -> the
      ONE contact on each deal with the Bill Payer label. No email matching;
    * written only when exactly one contact results for the payer, that contact gets one code only, and its
      property is empty. Same code = nothing to do; a different code is listed (`conflict`), never overwritten;
      no deal, no label, several labelled contacts, several contacts or several codes = listed, never written;
    * a contact claimed by several codes (a child with two Famly payers, left over from the EY migration; Drew
      2026-12-11: the HubSpot Bill Payer label is the truth): the payer whose email is the contact's keeps it,
      the others are listed `extra_famly_payer` to fix in Famly;
    * one PATCH per contact (`HubSpotDealWriter.write_bill_payer_code`), never retried.
Dry run (default) writes nothing. CSV in reports/ with ids, codes and outcomes only (no names or emails). Never
writes Famly, Xero or a deal.
"""

import csv
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

REPORTS_DIR = Path("reports")
BATCH = 100
WRITE_PAUSE_SECONDS = 0.15

WOULD_WRITE, WRITTEN, FAILED, SAME, CONFLICT = "would_write", "written", "failed", "already_set", "conflict"
NO_DEAL, NO_LABEL, SEVERAL_LABELLED, SEVERAL_CONTACTS, SEVERAL_CODES, NOT_IN_FAMLY, READ_FAILED = (
    "no_operations_deal", "no_bill_payer_label", "several_labelled_contacts", "payer_contacts_differ",
    "contact_has_several_codes", "payer_not_in_famly", "read_failed")
TAINTED, EXTRA_PAYER = "contact_in_ambiguous_payer", "extra_famly_payer"


@dataclass
class Row:
    bill_payer_id: str
    site: str
    code: str
    status: str = ""
    contact_id: str = ""
    deal_ids: list = field(default_factory=list)


def codes(path=None) -> dict:
    """{bill payer id: (site, code)} for linked payers and shared payers (the primary's code)."""
    from actions.xero_sync import store

    own = {r["bill_payer_id"]: (r["site"], r["code"]) for r in store.all_rows(path)
           if r.get("code") and r.get("status") == store.LINKED}
    out = dict(own)
    with store.connect(path) as conn:
        for bp, primary, site in conn.execute("SELECT bill_payer_id, primary_bill_payer_id, site FROM shared_codes"):
            if bp not in own and primary in own:
                out[bp] = (site, own[primary][1])
    return out


def label_type_id(hubspot) -> int:
    from actions.onboard_dry_run.links import load_labels

    found = {i["typeId"] for i in load_labels(hubspot).bill_payer_deal_side if isinstance(i.get("typeId"), int)}
    if len(found) != 1:
        raise RuntimeError("Bill Payer label not found (or more than one) on deal -> contact")
    return found.pop()


def labelled_contact(hubspot, deal_id: str, type_id: int) -> tuple[str, str]:
    """(contact id or "", status): the ONE contact on the deal with the Bill Payer label."""
    found = {a["id"] for a in hubspot.associations("deal", deal_id, "contact")
             if any(t.get("typeId") == type_id for t in a.get("types") or [])}
    if not found:
        return "", NO_LABEL
    if len(found) > 1:
        return "", SEVERAL_LABELLED
    return found.pop(), ""


def plan(payer_codes: dict, payer_children: dict, operations_deals, hubspot, type_id: int) -> list:
    """One Row per payer with a code; status set for those that cannot be written. Memory only."""
    rows, tainted = [], set()
    for bp, (site, code) in sorted(payer_codes.items()):
        row = Row(bp, site, code)
        rows.append(row)
        if bp not in payer_children:
            row.status = NOT_IN_FAMLY
            continue
        try:
            deals = sorted({d for child in payer_children[bp] for d in operations_deals(child)})
            row.deal_ids = deals
            if not deals:
                row.status = NO_DEAL
                continue
            found, problems = set(), set()
            for deal in deals:
                contact, problem = labelled_contact(hubspot, deal, type_id)
                if contact:
                    found.add(contact)
                else:
                    problems.add(problem)
        except Exception as exc:  # noqa: BLE001 - one payer must not stop the run
            logger.warning("bp-code-sync: payer=%s read failed (%s)", bp, type(exc).__name__)
            row.status = READ_FAILED
            continue
        if len(found) > 1:
            row.status = SEVERAL_CONTACTS
            tainted |= found
        elif SEVERAL_LABELLED in problems:
            row.status = SEVERAL_LABELLED
        elif not found:
            row.status = NO_LABEL
        else:
            row.contact_id = found.pop()
    by_contact: dict = {}
    for row in rows:
        if row.contact_id and not row.status:
            by_contact.setdefault(row.contact_id, set()).add(row.code)
    for row in rows:
        if row.contact_id and not row.status and row.contact_id in tainted:
            row.status = TAINTED                # an ambiguous payer also points at this contact: a person checks
        elif row.contact_id and not row.status and len(by_contact[row.contact_id]) > 1:
            row.status = SEVERAL_CODES          # resolved by email in `resolve_by_email`, else listed
    return rows


def resolve_by_email(rows: list, payer_emails: dict, contacts: dict) -> None:
    """Drew 2026-12-11: a child with two Famly payers is left over from the EY migration; the Bill Payer label in
    HubSpot is the truth. For a contact claimed by several codes, the payer whose email is one of the contact's
    emails keeps the contact; the others become `extra_famly_payer` (to fix in Famly, never written). None or
    several distinct codes matching = all stay `contact_has_several_codes`. Emails in memory only."""
    from actions.onboard_dry_run.famly_reads import normalise_email

    groups: dict = {}
    for row in rows:
        if row.status == SEVERAL_CODES:
            groups.setdefault(row.contact_id, []).append(row)
    for contact_id, group in groups.items():
        emails = (contacts.get(contact_id) or {}).get("emails") or set()
        matching = [r for r in group if normalise_email(payer_emails.get(r.bill_payer_id)) in emails]
        if len({r.code for r in matching}) != 1:
            continue
        code = matching[0].code
        for row in group:
            row.status = "" if row.code == code else EXTRA_PAYER


def run(hubspot, payer_children: dict, operations_deals, *, confirm: bool = False, writer=None,
        payer_codes: dict | None = None, payer_emails: dict | None = None, reports_dir=None,
        sleep=time.sleep) -> dict:
    payer_codes = codes() if payer_codes is None else payer_codes
    rows = plan(payer_codes, payer_children, operations_deals, hubspot, label_type_id(hubspot))
    contact_ids = sorted({r.contact_id for r in rows if r.contact_id and r.status in ("", SEVERAL_CODES)})
    contacts: dict = {}
    for start in range(0, len(contact_ids), BATCH):
        contacts.update(hubspot.contact_bill_payer_codes(contact_ids[start:start + BATCH]))
    resolve_by_email(rows, payer_emails or {}, contacts)
    current = {cid: c["code"] for cid, c in contacts.items()}
    todo = [r for r in rows if r.contact_id and not r.status]
    written: set = set()
    for row in todo:
        if row.contact_id not in current:
            row.status = READ_FAILED
            continue
        now = current[row.contact_id]
        if now:
            row.status = SAME if now.upper() == row.code.upper() else CONFLICT
            continue
        if not confirm:
            row.status = WOULD_WRITE
            continue
        if row.contact_id in written:                      # shared payers: the same code, sent once
            row.status = WRITTEN
            continue
        try:
            (writer or hubspot).write_bill_payer_code(row.contact_id, row.code)   # one PATCH, never retried
            row.status = WRITTEN
            written.add(row.contact_id)
        except Exception as exc:  # noqa: BLE001 - one contact must not stop the run
            row.status = FAILED
            logger.warning("bp-code-sync: contact=%s not written (%s, HTTP %s)", row.contact_id,
                           type(exc).__name__, getattr(exc, "status_code", None))
        sleep(WRITE_PAUSE_SECONDS)
    target_dir = Path(reports_dir or REPORTS_DIR)
    target_dir.mkdir(parents=True, exist_ok=True)
    tag = "" if confirm else "_dryrun"
    report = target_dir / f"bp_code_sync{tag}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    with report.open("w", newline="", encoding="utf-8") as handle:
        out = csv.writer(handle)
        out.writerow(["bill_payer_id", "site", "code", "status", "contact_id", "deal_ids"])
        for r in sorted(rows, key=lambda r: (r.status, r.site, r.code)):
            out.writerow([r.bill_payer_id, r.site, r.code, r.status, r.contact_id, " ".join(r.deal_ids)])
    counts: dict = {}
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1
    mode = "live" if confirm else "dry_run"
    logger.info("bp-code-sync: mode=%s payers=%d %s", mode, len(rows), dict(sorted(counts.items())))
    return {"mode": mode, "payers": len(rows), "counts": dict(sorted(counts.items())), "report": str(report)}
