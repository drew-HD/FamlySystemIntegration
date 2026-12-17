"""xero-contacts-sync: every live Famly bill payer -> ONE Xero contact in its nursery's company (step 2).

Link key: the bill payer's BP code (store.py), set as the Xero contact's AccountNumber. Famly is never written.
Per bill payer:
  (a) it has a code and a Xero contact has that AccountNumber -> linked; the Name is updated if it differs.
  (b) else ONE Xero contact matched by the payer's email (case ignored), else by a child's URN as AccountNumber,
      else by exact name (Drew 2026-12-10), with no other contact matching any of the three -> link it
      (AccountNumber = code, email cleared). Several contacts, another child's URN on it, a contact already
      carrying a BP code, an archived contact, a URN/name match with a different email, an Account Number holding
      another reference, or a contact person with an email = HELD, nothing written. New
      holds go to Slack as ONE summary per site per run (names + ids).
  (c) no contact matches either -> create (Name, AccountNumber = code; never an email).
Write order: code stored (pending) FIRST, then ONE Xero write (never retried), then linked + contact id. A pending
code found next run is looked up first, so a retry never makes a second contact.

Modes: dry (default) writes nothing (it reads the code store) and allocates no code; live (--confirm + XERO_SYNC_MODE=live) writes.
Logs and the CSV carry ids, codes and outcome codes only. Names may go to Slack (CLAUDE.md); emails never leave
memory.
"""

import csv
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from core import xero

from . import store

logger = logging.getLogger(__name__)

BILL_PAYERS_QUERY = Path(__file__).with_name("bill_payers.graphql")
REPORTS = Path("reports")
CODE_RE = re.compile(r"^BP\d{4}[A-Z]{2}$")

# outcomes
LINKED_OK, NAME_UPDATED, WOULD_UPDATE_NAME = "linked", "name_updated", "would_update_name"
LINKED_EXISTING, WOULD_LINK = "linked_existing", "would_link"
CREATED, WOULD_CREATE = "created", "would_create"
HELD = "held"
SHARED, WOULD_SHARE = "shared", "would_share"  # a duplicate Famly payer uses its primary's code and contact
CODE_RESTORED, WOULD_RESTORE_CODE = "code_restored", "would_restore_code"
LINKED_ARCHIVED = "linked_archived"  # an inactive family's archived contact: left as it is (archive.py)
LINKED_OUTCOMES = {LINKED_OK, NAME_UPDATED, LINKED_EXISTING, CREATED, CODE_RESTORED, LINKED_ARCHIVED}
# hold notes
AMBIGUOUS = "ambiguous"
ALREADY_CODED, XERO_REJECTED = "email_used_by_other_payer", "xero_rejected"
PRIMARY_HELD, SHARE_BROKEN = "duplicate_primary_held", "shared_payer_no_longer_duplicate"
CODE_CONTACT_MISSING = "code_contact_missing"
UNARCHIVE_REFUSED = "unarchive_refused"
HOLD_TEXT = {
    AMBIGUOUS: "its code is on more than one Xero contact",
    ALREADY_CODED: "another bill payer (different name) has the same email",
    XERO_REJECTED: "Xero rejected the contact write (e.g. a duplicate name)",
    PRIMARY_HELD: "it duplicates another bill payer (same name and email) that is held",
    SHARE_BROKEN: "it shares another bill payer's Xero contact but no longer has the same name and email",
    CODE_CONTACT_MISSING: "it was linked, but no Xero contact has its code any more",
    UNARCHIVE_REFUSED: "it has an active child but Xero refused to unarchive its contact: unarchive it by hand",
}


def sync_mode() -> str:
    mode = os.environ.get("XERO_SYNC_MODE", "off").strip().lower()
    return mode if mode in ("off", "dry", "live") else "off"


@dataclass
class BillPayer:
    id: str
    name: str
    email: str
    child_ids: list = field(default_factory=list)
    email_source: str = "famly"  # famly | recipient (Famly payer has none: its invoice recipient's) | none


def recipient_email(payer_name: str, recipients: list) -> str:
    """Drew 2026-12-10: a payer with no email uses its invoice recipients' email: the only one, or, when they
    differ, the one whose name matches the payer's (case and spacing ignored). Else ""."""
    rows = [(_name(r.get("name")), str(r.get("email") or "").strip().lower())
            for r in recipients or [] if isinstance(r, dict)]
    emails = {e for _, e in rows if e}
    if len(emails) == 1:
        return emails.pop()
    named = {e for n, e in rows if e and n and n == _name(payer_name)}
    return named.pop() if len(named) == 1 else ""


def read_bill_payers(gql, site_id: str, strict: bool = False) -> list[BillPayer]:
    """Live payers with a child; a payer with no email takes `recipient_email` (Famly is never written).
    `strict` (archiving, where a payer not listed counts as gone): a malformed payer or child raises."""
    out, cursor = [], None
    while True:
        body = gql.execute(query_path=BILL_PAYERS_QUERY, variables={"siteIds": [site_id], "next": cursor},
                           operation_name="XeroSyncBillPayers")
        listing = ((body.get("data") or {}).get("billPayers") or {}).get("listBySiteIds") or {}
        if not isinstance(listing.get("result"), list):  # never a partial list: a payer not listed counts as gone
            raise xero.XeroError("Famly's bill payer list has an unknown shape")
        for n in listing["result"]:
            if strict and not _readable(n):
                raise xero.XeroError("Famly's bill payer list has an unreadable bill payer")
            if not isinstance(n, dict) or n.get("deletedAt") or not n.get("billPayerId"):
                continue
            kids = [c.get("childId") for c in n.get("children") or [] if isinstance(c, dict) and c.get("childId")]
            if not kids:  # a payer with no child bills nobody: skipped
                continue
            name = str(n.get("name") or "").strip()
            email, source = str(n.get("email") or "").strip().lower(), "famly"
            if not email:
                email = recipient_email(name, n.get("invoiceRecipients"))
                source = "recipient" if email else "none"
            out.append(BillPayer(n["billPayerId"], name, email, kids, source))
        cursor = listing.get("next")
        if not cursor:
            return out


def _readable(n) -> bool:
    if not isinstance(n, dict) or not n.get("billPayerId"):
        return False
    kids = n.get("children")
    return bool(n.get("deletedAt")) or (isinstance(kids, list)
                                        and all(isinstance(c, dict) and c.get("childId") for c in kids))


def _account(c: dict) -> str:
    return str(c.get("AccountNumber") or "").strip().upper()


def _email(c: dict) -> str:
    return str(c.get("EmailAddress") or "").strip().lower()


def _person_email(c: dict) -> bool:
    return any(isinstance(p, dict) and (str(p.get("EmailAddress") or "").strip() or p.get("IncludeInEmails"))
               for p in c.get("ContactPersons") or [])


URN_SHAPE = re.compile(r"^HD\d{4}[A-Z]{2}$")
URN_IN_TEXT = re.compile(r"\bHD\d{4}[A-Z]{2}\b")


def _name(value) -> str:
    return " ".join(str(value or "").split()).lower()


def match(payer: BillPayer, urns: set, contacts: list[dict], taken=lambda c: False) -> tuple[str, dict | None]:
    """('link', contact) or ('create', None) for a payer with no linked code (Drew 2026-12-10: get them all in Xero).

    Signals, best first: the payer's email (4), a child's URN in the AccountNumber (2; old sibling values count
    only if every URN in them is this payer's), the exact name (1, case and spacing ignored). A contact that is
    `taken` (already carries a BP code, or another payer got it this run) is never a candidate. A URN-only match
    on a contact with someone else's email is not a candidate (a new contact is created); a name-only match is
    linked whatever its email. Several candidates: the highest score; a tie: active before archived, then the
    first in Xero's order. An archived contact is never a candidate (Xero's API cannot edit one; Drew
    2026-12-10: use the live one), so an archived-only match gets a new contact. Whatever the AccountNumber held is overwritten by the BP code; an archived contact is
    made active and contact persons' emails are cleared by the link itself."""
    def score(c: dict) -> int:
        account_urns = set(URN_IN_TEXT.findall(_account(c)))
        by_email = bool(payer.email) and _email(c) == payer.email
        by_urn = bool(urns & account_urns) and (len(account_urns) == 1 or account_urns <= urns)
        by_name = bool(payer.name) and _name(c.get("Name")) == _name(payer.name)
        if by_urn and not by_email and not by_name and _email(c) and payer.email:
            by_urn = False  # URN alone, another person's email: create instead (Drew 2026-12-10)
        return 4 * by_email + 2 * by_urn + by_name

    ranked = [(score(c), c.get("ContactStatus") != "ARCHIVED", -i, c)
              for i, c in enumerate(contacts) if not taken(c) and c.get("ContactStatus") != "ARCHIVED"]
    ranked = [r for r in ranked if r[0]]
    if not ranked:
        return "create", None
    best = max(ranked, key=lambda r: r[:3])[3]
    if payer.name and _name(best.get("Name")) != _name(payer.name):
        # renaming `best` would clash with an active contact already called this (Xero: names unique among active
        # contacts). If that contact is a candidate matched as strongly by email, it is the payer's: link it instead;
        # otherwise `best` is linked keeping its own name (see SiteSync._name_taken).
        top = max(ranked, key=lambda r: r[:3])[0]
        named = [r for r in ranked if _name(r[3].get("Name")) == _name(payer.name) and top >= 4 and r[0] >= 4]
        if named:
            return "link", max(named, key=lambda r: r[:3])[3]
    return "link", best


def _email_note(payer: BillPayer) -> str:
    """CSV note so a missing Famly email gets fixed in Famly (the sync never writes Famly)."""
    return {"recipient": "famly_payer_email_missing_used_recipient",
            "none": "famly_payer_email_missing"}.get(payer.email_source, "")


MINIMAL_LINK = {"Name", "AccountNumber", "EmailAddress"}


def link_extras(contact: dict) -> dict:
    """Drew 2026-12-09/10: a linked contact loses its email and its contact persons' emails (names kept)."""
    extras = {"EmailAddress": ""}
    persons = [p for p in contact.get("ContactPersons") or [] if isinstance(p, dict)
               and (str(p.get("FirstName") or "").strip() or str(p.get("LastName") or "").strip())]
    if contact.get("ContactPersons"):  # the list is replaced: unnamed persons are dropped, not sent empty
        extras["ContactPersons"] = [{"FirstName": p.get("FirstName") or "", "LastName": p.get("LastName") or "",
                                     "EmailAddress": "", "IncludeInEmails": False} for p in persons]
    return extras


@dataclass
class Row:
    bill_payer_id: str
    site: str
    outcome: str
    code: str = ""
    xero_contact_id: str = ""
    note: str = ""


class SiteSync:
    def __init__(self, site: str, suffix: str, client, live: bool, post: Callable[[str], None],
                 store_path: Path | None = None):
        self.active: set | None = None  # ids of payers with an active or future child; None = not known, all count as active
        self.site, self.suffix, self.client, self.live, self.post = site, suffix, client, live, post
        self.store_path = store_path
        self.contacts: list[dict] = []
        self.by_code: dict[str, dict] = {}
        self.dup_codes: set = set()
        self.new_holds: list[str] = []  # new or changed holds this run: ONE Slack summary at the end
        self.person_email_left: list[str] = []  # links where Xero kept a contact person's email
        # (payer, Xero's validation messages) per rejected write: may name people, so terminal only (cli), never logs
        self.rejections: list[tuple] = []
        # claimed this run (link or would-link): a second payer with a claimed email (different name) is held;
        # a claimed contact is skipped when matching, so that payer gets its own contact
        self.claimed_emails: set = set()
        self.claimed_ids: set = set()
        self.email_owners: dict[str, set] = {}  # contact id -> payers whose email it carries (reserved for them)

    def load(self) -> None:
        self.contacts = self.client.list_contacts()
        for c in self.contacts:
            code = _account(c)
            if CODE_RE.match(code):
                if code in self.by_code:
                    self.dup_codes.add(code)
                self.by_code[code] = c

    def _name_taken(self, name: str, contact: dict) -> bool:
        """Another ACTIVE contact already has this name (case and spacing ignored)."""
        return any(c is not contact and c.get("ContactStatus") != "ARCHIVED" and _name(c.get("Name")) == _name(name)
                   for c in self.contacts)

    def reserve(self, payers: list[BillPayer]) -> None:
        """A contact carrying a payer's email is reserved for that payer: another payer's URN/name match never
        takes it first, whatever the order of the run."""
        emails: dict[str, set] = {}
        for p in payers:
            if p.email:
                emails.setdefault(p.email, set()).add(p.id)
        for c in self.contacts:
            if _email(c) in emails:
                self.email_owners[c.get("ContactID")] = emails[_email(c)]

    def _claim(self, contact: dict | None, payer: BillPayer, urns: set) -> None:
        if payer.email:
            self.claimed_emails.add(payer.email)
        if contact is not None:  # a second payer of the same child (split bills) gets its own contact
            self.claimed_ids.add(contact.get("ContactID"))

    def hold(self, payer: BillPayer, note: str, code: str = "") -> Row:
        if self.live and store.mark_held(payer.id, self.site, note, self.store_path):
            self.new_holds.append(f"{payer.name} (Famly {payer.id}): {HOLD_TEXT[note]}")
        logger.info("xero contacts: bill payer %s held (%s)", payer.id, note)
        return Row(payer.id, self.site, HELD, code, "", ";".join(n for n in (note, _email_note(payer)) if n))

    def one(self, payer: BillPayer, urns: set) -> Row:
        saved = store.get(payer.id, self.store_path)  # read in dry runs too; only live writes
        code = (saved or {}).get("code") or ""
        if code:
            if code in self.dup_codes:
                return self.hold(payer, AMBIGUOUS, code)
            contact = self.by_code.get(code)
            if contact is not None:
                return self._linked(payer, code, contact)
            if saved.get("xero_contact_id"):  # it was linked once: never matched or created again (sticky)
                return self._restore_code(payer, code, saved["xero_contact_id"])
        if payer.email and payer.email in self.claimed_emails:  # a different person with the same email
            return self.hold(payer, ALREADY_CODED, code)
        _, contact = match(payer, urns, self.contacts,
                           taken=lambda c: bool(CODE_RE.match(_account(c))) or c.get("ContactID") in self.claimed_ids
                           or payer.id not in self.email_owners.get(c.get("ContactID"), {payer.id}))
        self._claim(contact, payer, urns)
        if not self.live:
            return Row(payer.id, self.site, WOULD_LINK if contact else WOULD_CREATE, "",
                       (contact or {}).get("ContactID", ""), _email_note(payer))
        code = store.allocate(payer.id, self.site, self.suffix, self.store_path)  # stored BEFORE the Xero write
        body = {"Name": payer.name, "AccountNumber": code}
        if contact is not None and self._name_taken(payer.name, contact):
            del body["Name"]  # another active contact has this name: keep the contact's own (Xero would refuse)
        if contact is not None:
            body.update(link_extras(contact))
        try:
            saved_contact = self.client.save_contact(body, contact.get("ContactID") if contact else None)
        except xero.XeroError as exc:
            if exc.status_code != 400:
                raise
            self.rejections.append((payer, exc.validation))
            if contact is None or set(body) <= MINIMAL_LINK:
                return self.hold(payer, XERO_REJECTED, code)
            # a 400 changed nothing: try once more with only name, code and no email (contact persons / unarchive
            # dropped); a contact-person email left behind is flagged in Slack below
            minimal = {k: v for k, v in body.items() if k in MINIMAL_LINK}
            try:
                saved_contact = self.client.save_contact(minimal, contact.get("ContactID"))
            except xero.XeroError as exc2:
                if exc2.status_code != 400:
                    raise
                self.rejections.append((payer, exc2.validation))
                return self.hold(payer, XERO_REJECTED, code)
            if saved_contact.get("ContactStatus") == "ARCHIVED":
                self.person_email_left.append(f"{payer.name} (Famly {payer.id}, Xero {saved_contact['ContactID']}): "
                                              "still archived")
        store.mark_linked(payer.id, saved_contact["ContactID"], self.store_path)
        self.by_code[code] = saved_contact
        if _person_email(saved_contact):  # Xero kept a contact person's email: flag, never hold (Drew 2026-12-10)
            self.person_email_left.append(f"{payer.name} (Famly {payer.id}, Xero {saved_contact['ContactID']})")
        if contact is not None:  # the local copy now matches Xero: code set, email gone
            contact.update({"AccountNumber": code, "EmailAddress": ""})
        logger.info("xero contacts: bill payer %s %s as %s", payer.id, "linked" if contact else "created", code)
        return Row(payer.id, self.site, LINKED_EXISTING if contact else CREATED, code, saved_contact["ContactID"],
                   _email_note(payer))

    def duplicate(self, payer: BillPayer, primary: BillPayer, primary_row: Row) -> Row:
        """Same name + email as `primary`: one Xero contact for both (Drew 2026-12-10). No Xero write."""
        if primary_row.outcome in LINKED_OUTCOMES:
            if self.live:
                store.set_shared(payer.id, primary.id, self.site, self.store_path)
                logger.info("xero contacts: bill payer %s shares %s with %s", payer.id, primary_row.code, primary.id)
            return Row(payer.id, self.site, SHARED if self.live else WOULD_SHARE, primary_row.code,
                       primary_row.xero_contact_id, f"shares_with:{primary.id}")
        if primary_row.outcome in (WOULD_LINK, WOULD_CREATE, WOULD_UPDATE_NAME, WOULD_RESTORE_CODE):
            return Row(payer.id, self.site, WOULD_SHARE, primary_row.code, primary_row.xero_contact_id,
                       f"shares_with:{primary.id}")
        return self.hold(payer, PRIMARY_HELD)

    def _restore_code(self, payer: BillPayer, code: str, contact_id: str) -> Row:
        """The payer's linked contact lost its BP code (Drew 2026-12-14: something rewrote AccountNumber on 6
        contacts after the 10 Dec links). Put the code back on that SAME contact when it is still active and
        carries no BP code; else held (gone, archived or recoded), never matched or created again."""
        contact = next((c for c in self.contacts if c.get("ContactID") == contact_id), None)
        if contact is None or contact.get("ContactStatus") == "ARCHIVED" or CODE_RE.match(_account(contact)):
            return self.hold(payer, CODE_CONTACT_MISSING, code)
        if not self.live:
            return Row(payer.id, self.site, WOULD_RESTORE_CODE, code, contact_id)
        try:
            self.client.save_contact({"AccountNumber": code}, contact_id)
        except xero.XeroError as exc:
            if exc.status_code != 400:
                raise
            self.rejections.append((payer, exc.validation))
            return self.hold(payer, XERO_REJECTED, code)
        store.mark_linked(payer.id, contact_id, self.store_path)
        contact["AccountNumber"] = code
        self.by_code[code] = contact
        logger.info("xero contacts: bill payer %s code %s put back on its contact", payer.id, code)
        return Row(payer.id, self.site, CODE_RESTORED, code, contact_id)

    def _linked(self, payer: BillPayer, code: str, contact: dict) -> Row:
        cid = contact.get("ContactID", "")
        archived = contact.get("ContactStatus") == "ARCHIVED"
        if archived and self.active is not None and payer.id not in self.active:
            if self.live:
                store.mark_linked(payer.id, cid, self.store_path)
            return Row(payer.id, self.site, LINKED_ARCHIVED, code, cid)
        if archived or (payer.name and str(contact.get("Name") or "").strip() != payer.name
                        and not self._name_taken(payer.name, contact)):
            if not self.live:
                return Row(payer.id, self.site, WOULD_UPDATE_NAME, code, cid)
            change = {"Name": payer.name} if payer.name else {}
            if archived:
                change["ContactStatus"] = "ACTIVE"  # Drew 2026-12-10: unarchive
            try:
                self.client.save_contact(change, cid)
            except xero.XeroError as exc:
                if exc.status_code == 400:
                    self.rejections.append((payer, exc.validation))
                    return self.hold(payer, UNARCHIVE_REFUSED if archived else XERO_REJECTED, code)
                raise
            store.mark_linked(payer.id, cid, self.store_path)
            return Row(payer.id, self.site, NAME_UPDATED, code, cid)
        if self.live:
            store.mark_linked(payer.id, cid, self.store_path)
        return Row(payer.id, self.site, LINKED_OK, code, cid)


rejections: list[tuple] = []  # the last run_site's Xero rejections, for the CLI to show on a terminal


def run_site(site: str, suffix: str, payers: list[BillPayer], urns_by_child: dict, client, live: bool,
             post: Callable[[str], None], limit: int | None = None, store_path: Path | None = None,
             active_children: Callable[[], set] | None = None) -> list[Row]:
    """`active_children()`: ids of the children active today or later, read only when a coded contact is archived: it
    is unarchived only for a payer with one of them (None = any payer). An empty answer raises."""
    rejections.clear()  # first, so a failed load never shows the previous site's rejections
    primary_of = duplicates(payers, store_path)  # grouped over ALL payers, so --limit never splits a pair
    sync = SiteSync(site, suffix, client, live, post, store_path)
    sync.load()
    if active_children is not None and any(c.get("ContactStatus") == "ARCHIVED" for c in sync.by_code.values()):
        kids = active_children()
        if not kids:
            raise xero.XeroError("Famly listed no active children")
        sync.active = {p.id for p in payers if kids & set(p.child_ids)}
        sync.active |= {primary_of[i] for i in sync.active if i in primary_of}  # one contact for both
    sync.reserve(payers)
    rows = []
    chosen = list(payers[:limit] if limit else payers)
    chosen_ids = {p.id for p in chosen}
    by_id = {p.id: p for p in payers}
    for dup_id in [i for i in chosen_ids if i in primary_of]:
        if primary_of[dup_id] not in chosen_ids:  # run the primary too
            chosen.append(by_id[primary_of[dup_id]])
            chosen_ids.add(primary_of[dup_id])
    done: dict[str, Row] = {}
    try:
        for payer in chosen:  # primaries (and everyone else) first, duplicates after their primary
            if payer.id in primary_of:
                continue
            if store.shared_primary(payer.id, store_path):  # shared once, pair broken: never matched on its own
                rows.append(sync.hold(payer, SHARE_BROKEN))
                continue
            urns = {str(urns_by_child.get(c) or "").strip().upper() for c in payer.child_ids} - {""}
            done[payer.id] = row = sync.one(payer, urns)
            rows.append(row)
        for payer in chosen:
            if payer.id in primary_of:
                primary_row = done.get(primary_of[payer.id])
                rows.append(sync.duplicate(payer, by_id[primary_of[payer.id]], primary_row) if primary_row
                            else sync.hold(payer, PRIMARY_HELD))
    finally:  # holds already stored must reach Slack even if a later payer stops the run
        rejections.extend(sync.rejections)
        if sync.new_holds:
            post(summary_text(site, sync.new_holds))
        if sync.person_email_left:
            post(f"Xero sync ({site}): linked, but Xero kept a contact person's email (or the contact is still "
                 f"archived) on {len(sync.person_email_left)} contact(s); fix it by hand:\n" + "\n".join(f"- {x}" for x in sync.person_email_left[:30]))
    return rows


def duplicates(payers: list[BillPayer], store_path: Path | None = None) -> dict[str, str]:
    """{duplicate payer id: primary payer id} for payers with the same name AND email (both non-empty).
    A payer with its own code is never made a duplicate. The primary: one already recorded as primary, else one
    with a code, else the first in Famly's order."""
    groups: dict[tuple, list[BillPayer]] = {}
    for p in payers:
        if p.email and p.name:
            groups.setdefault((_name(p.name), p.email), []).append(p)
    out = {}
    for group in groups.values():
        if len(group) < 2:
            continue
        coded = [p for p in group if (store.get(p.id, store_path) or {}).get("code")]
        shared = {p.id for p in group if store.shared_primary(p.id, store_path)}
        recorded = {store.shared_primary(p.id, store_path) for p in group} - {""}
        primary = (next((p for p in group if p.id in recorded), None) or (coded[0] if coded else None)
                   or next((p for p in group if p.id not in shared), None))
        if primary is None:  # every member shares a primary that left the group: each is held SHARE_BROKEN
            continue
        for p in group:
            if p is not primary and p not in coded:
                out[p.id] = primary.id
    return out


SUMMARY_LINES = 30


def summary_text(site: str, holds: list[str]) -> str:
    lines = holds[:SUMMARY_LINES]
    more = len(holds) - len(lines)
    return (f"Xero sync ({site}): {len(holds)} bill payer(s) newly held, nothing written for them. Fix them in Xero "
            "or Famly; the next run checks again.\n" + "\n".join(f"- {h}" for h in lines)
            + (f"\n... and {more} more (see the latest reports/xero_contacts_live_*.csv)" if more else ""))


def write_csv(rows: list[Row], live: bool) -> Path:
    REPORTS.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = REPORTS / f"xero_contacts_{'live' if live else 'dryrun'}_{stamp}.csv"
    with open(path, "w", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(["bill_payer_id", "site", "outcome", "code", "xero_contact_id", "note"])
        for r in rows:
            w.writerow([r.bill_payer_id, r.site, r.outcome, r.code, r.xero_contact_id, r.note])
    return path
