"""xero-contacts-sync: every live Famly bill payer -> ONE Xero contact in its nursery's company (step 2).

Link key: the bill payer's BP code (store.py), set as the Xero contact's AccountNumber. Famly is never written.
Per bill payer:
  (a) it has a code and a Xero contact has that AccountNumber -> linked; the Name is updated if it differs.
  (b) else exactly one ACTIVE Xero contact has the payer's email (case ignored) AND exactly one has one of the
      payer's children's URNs as AccountNumber, and it is the same contact -> link it (AccountNumber = code,
      email cleared). Email or URN alone, several, a contact already carrying a BP code, an archived contact, or a
      contact person with an email = HELD (Slack once: name + ids), nothing written.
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
# hold notes
EMAIL_ONLY, URN_ONLY, AMBIGUOUS = "email_only", "urn_only", "ambiguous"
ALREADY_CODED, ARCHIVED, PERSON_EMAIL = "contact_has_bp_code", "contact_archived", "contact_person_email"
CODE_ARCHIVED, XERO_REJECTED = "code_contact_archived", "xero_rejected"
CODE_CONTACT_MISSING = "code_contact_missing"
HOLD_TEXT = {
    EMAIL_ONLY: "a Xero contact has the same email but not the child's URN",
    URN_ONLY: "a Xero contact has the child's URN but not the same email",
    AMBIGUOUS: "more than one Xero contact matches",
    ALREADY_CODED: "the matching Xero contact is already linked to another bill payer",
    ARCHIVED: "the matching Xero contact is archived",
    PERSON_EMAIL: "the matching Xero contact has a contact person with an email (cannot be cleared safely)",
    CODE_ARCHIVED: "its Xero contact (by code) is archived",
    XERO_REJECTED: "Xero rejected the contact write (e.g. a duplicate name)",
    CODE_CONTACT_MISSING: "it was linked, but no Xero contact has its code any more",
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


def read_bill_payers(gql, site_id: str) -> list[BillPayer]:
    out, cursor = [], None
    while True:
        body = gql.execute(query_path=BILL_PAYERS_QUERY, variables={"siteIds": [site_id], "next": cursor},
                           operation_name="XeroSyncBillPayers")
        listing = ((body.get("data") or {}).get("billPayers") or {}).get("listBySiteIds") or {}
        for n in listing.get("result") or []:
            if not isinstance(n, dict) or n.get("deletedAt") or not n.get("billPayerId"):
                continue
            kids = [c.get("childId") for c in n.get("children") or [] if isinstance(c, dict) and c.get("childId")]
            if kids:  # a payer with no child bills nobody: skipped
                out.append(BillPayer(n["billPayerId"], str(n.get("name") or "").strip(),
                                     str(n.get("email") or "").strip().lower(), kids))
        cursor = listing.get("next")
        if not cursor:
            return out


def _account(c: dict) -> str:
    return str(c.get("AccountNumber") or "").strip().upper()


def _email(c: dict) -> str:
    return str(c.get("EmailAddress") or "").strip().lower()


def _person_email(c: dict) -> bool:
    return any(isinstance(p, dict) and (str(p.get("EmailAddress") or "").strip() or p.get("IncludeInEmails"))
               for p in c.get("ContactPersons") or [])


def match(payer: BillPayer, urns: set, contacts: list[dict]) -> tuple[str, dict | None]:
    """(outcome, contact) for a payer with no linked code: ('link', c), ('create', None) or ('hold:<note>', None)."""
    by_email = [c for c in contacts if payer.email and _email(c) == payer.email]
    by_urn = [c for c in contacts if urns and _account(c) in urns]
    if not by_email and not by_urn:
        return "create", None
    if len(by_email) > 1 or len(by_urn) > 1:
        return f"hold:{AMBIGUOUS}", None
    if not by_urn:
        return f"hold:{EMAIL_ONLY}", None
    if not by_email:
        return f"hold:{URN_ONLY}", None
    if by_email[0] is not by_urn[0]:
        return f"hold:{AMBIGUOUS}", None
    c = by_email[0]
    if c.get("ContactStatus") == "ARCHIVED":
        return f"hold:{ARCHIVED}", None
    if _person_email(c):
        return f"hold:{PERSON_EMAIL}", None
    return "link", c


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
        self.site, self.suffix, self.client, self.live, self.post = site, suffix, client, live, post
        self.store_path = store_path
        self.contacts: list[dict] = []
        self.by_code: dict[str, dict] = {}
        self.dup_codes: set = set()
        # emails / URNs / contact ids a payer has claimed this run (link or would-link): a second payer matching
        # one of them is held, never linked or created over it
        self.claimed_emails: set = set()
        self.claimed_urns: set = set()
        self.claimed_ids: set = set()

    def load(self) -> None:
        self.contacts = self.client.list_contacts()
        for c in self.contacts:
            code = _account(c)
            if CODE_RE.match(code):
                if code in self.by_code:
                    self.dup_codes.add(code)
                self.by_code[code] = c

    def _claim(self, contact: dict | None, payer: BillPayer, urns: set) -> None:
        if payer.email:
            self.claimed_emails.add(payer.email)
        if contact is not None:  # a create claims no URN: a second payer of the same child (split bills) is fine
            self.claimed_urns.update(urns)
            self.claimed_ids.add(contact.get("ContactID"))

    def hold(self, payer: BillPayer, note: str, code: str = "") -> Row:
        if self.live and store.mark_held(payer.id, self.site, note, self.store_path):
            self.post(f"Xero sync held bill payer {payer.name} (Famly {payer.id}, {self.site}): {HOLD_TEXT[note]}. "
                      "Fix it in Xero or Famly; the next run checks again.")
        logger.info("xero contacts: bill payer %s held (%s)", payer.id, note)
        return Row(payer.id, self.site, HELD, code, "", note)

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
                return self.hold(payer, CODE_CONTACT_MISSING, code)
        verdict, contact = match(payer, urns, self.contacts)
        if verdict.startswith("hold:"):
            return self.hold(payer, verdict[5:], code)
        if contact is not None and CODE_RE.match(_account(contact)):
            return self.hold(payer, ALREADY_CODED, code)
        if (payer.email and payer.email in self.claimed_emails) or (urns & self.claimed_urns) \
                or (contact is not None and contact.get("ContactID") in self.claimed_ids):
            return self.hold(payer, ALREADY_CODED, code)
        self._claim(contact, payer, urns)
        if not self.live:
            return Row(payer.id, self.site, WOULD_LINK if contact else WOULD_CREATE, "",
                       (contact or {}).get("ContactID", ""))
        code = store.allocate(payer.id, self.site, self.suffix, self.store_path)  # stored BEFORE the Xero write
        body = {"Name": payer.name, "AccountNumber": code}
        if contact is not None:
            body["EmailAddress"] = ""  # Drew 2026-12-09: synced contacts lose their email
        try:
            saved_contact = self.client.save_contact(body, contact.get("ContactID") if contact else None)
        except xero.XeroError as exc:
            if exc.status_code == 400:
                return self.hold(payer, XERO_REJECTED, code)
            raise
        store.mark_linked(payer.id, saved_contact["ContactID"], self.store_path)
        self.by_code[code] = saved_contact
        if contact is not None:  # the local copy now matches Xero: code set, email gone
            contact.update({"AccountNumber": code, "EmailAddress": ""})
        logger.info("xero contacts: bill payer %s %s as %s", payer.id, "linked" if contact else "created", code)
        return Row(payer.id, self.site, LINKED_EXISTING if contact else CREATED, code, saved_contact["ContactID"])

    def _linked(self, payer: BillPayer, code: str, contact: dict) -> Row:
        cid = contact.get("ContactID", "")
        if contact.get("ContactStatus") == "ARCHIVED":
            return self.hold(payer, CODE_ARCHIVED, code)
        if payer.name and str(contact.get("Name") or "").strip() != payer.name:
            if not self.live:
                return Row(payer.id, self.site, WOULD_UPDATE_NAME, code, cid)
            try:
                self.client.save_contact({"Name": payer.name}, cid)
            except xero.XeroError as exc:
                if exc.status_code == 400:
                    return self.hold(payer, XERO_REJECTED, code)
                raise
            store.mark_linked(payer.id, cid, self.store_path)
            return Row(payer.id, self.site, NAME_UPDATED, code, cid)
        if self.live:
            store.mark_linked(payer.id, cid, self.store_path)
        return Row(payer.id, self.site, LINKED_OK, code, cid)


def run_site(site: str, suffix: str, payers: list[BillPayer], urns_by_child: dict, client, live: bool,
             post: Callable[[str], None], limit: int | None = None, store_path: Path | None = None) -> list[Row]:
    sync = SiteSync(site, suffix, client, live, post, store_path)
    sync.load()
    rows = []
    for payer in payers[:limit] if limit else payers:
        urns = {str(urns_by_child.get(c) or "").strip().upper() for c in payer.child_ids} - {""}
        rows.append(sync.one(payer, urns))
    return rows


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
