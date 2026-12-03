"""Famly -> HubSpot contact sync (Drew 2026-12-02: Famly owns the parents' personal data).

For each child with queued `Contact` webhook events (store.py) the worker re-reads the child and its contacts from
Famly (the webhook is only a hint) and finds the child's ONE operations deal exactly as the child sync does
(child_sync.find_deal: never ad hoc, never a guess). Then, per queued contact:
  * only contacts with parental responsibility go to HubSpot. Famly's public API has no parental-responsibility
    field (contact records are TITLE, OCCUPATION, RELATION, EXTRA_INFO, PLACE_OF_WORK), so the RELATION record
    stands in for it.
    TODO(parental responsibility): replace PARENTAL_RELATIONS with Famly's own field once one is readable.
    "Parent" is included because the onboarding and ad hoc workers write RELATION = Parent on every contact they
    create. Anything else (Grandparent, Nanny, blank) is skipped.
  * the HubSpot contact is one of the contacts ON THE DEAL: the one whose HUBSPOT reference in Famly is this Famly
    contact, else the one whose email (primary or additional) is this contact's email. Exactly one, never a guess.
  * first name, last name, email, mobile (Famly MOBILE -> `phone` and `mobilephone`), work phone (WORK ->
    `work_number`) and address (street, city, postcode; never state or country) are compared and ONLY the differing
    ones PATCHed, in ONE request, never retried (HubSpotDealWriter.write_contact_details). Equal values send nothing
    (our own writes echo back as webhooks).
    Blank in Famly = never cleared: listed in reports/famly_sync_contact_blanks.csv (ids and property names).
  * siblings (Drew 2026-12-03): when the HubSpot contact is also on another child's operations deal, that child's
    Famly contact for the same parent is read too. A field where the two Famly values differ is NOT patched (note
    `sibling_conflict:<properties>`) and, in live mode, Slack gets one flag (child names, deal links, property names;
    never values). The other fields are patched as usual.
  * dry runs (Drew 2026-12-03, as for the child sync): a contact that would be patched, or a label that would move,
    leaves the events queued (note `dry:...`) for the first live run; later dry runs skip them.
Then once per child, the bill payer: the ONE Famly bill payer billing the child (multiplier above 0) is matched to a
parental contact by email, and the HubSpot Bill Payer label on the deal is moved to that contact (removed from the others
first, then added: HubSpot allows one Bill Payer per deal; one call each, never retried, read back; an add that fails
after a removal leaves no Bill Payer and posts one Slack flag). Several Famly payers = a Slack flag only (once
per child until it is a single payer again). The label moves only with FAMLY_SYNC_MODE=live AND
FAMLY_SYNC_BILL_PAYER=on; otherwise the note says what would move.

Logs, notes and the events table carry ids, codes and property names only; parent names go only to Slack.
"""

import csv
import logging
import os
from datetime import date
from pathlib import Path

from . import child_sync, store

logger = logging.getLogger(__name__)

CONTACT_OBJECT = "Contact"
QUERY_PATH = Path(__file__).with_name("sync_contact.graphql")
OPERATION = "FamlySyncContacts"
BLANKS_CSV = Path("reports") / "famly_sync_contact_blanks.csv"
MAX_PAGES = 20
# TODO(parental responsibility): stand-in for Famly's parental responsibility, see the module docstring.
PARENTAL_RELATIONS = frozenset({"mother", "father", "parent"})
BILL_PAYER_ENV = "FAMLY_SYNC_BILL_PAYER"
SEVERAL_PAYERS = "several_famly_payers"
PAYER_WOULD_MOVE = "dry:bill_payer_label"
DEAL_PROPS = child_sync.PROPS + ("location_of_interest",)
# (HubSpot property, FamlyContact attribute)
# Drew 2026-12-03: Famly MOBILE -> `phone` and `mobilephone`; Famly WORK -> `work_number` (never the old text
# property `work_contact_number`). Onboarding reads the same properties the other way (actions/onboard/phone.py).
WORK_NUMBER = "work_number"
FIELDS = (("firstname", "first_name"), ("lastname", "last_name"), ("email", "email"),
          ("phone", "mobile"), ("mobilephone", "mobile"), (WORK_NUMBER, "work"),
          ("address", "street"), ("city", "city"), ("zip", "zip"))
PHONES = ("phone", "mobilephone", WORK_NUMBER)


def bill_payer_enabled() -> bool:
    return os.environ.get(BILL_PAYER_ENV, "").strip().lower() == "on"


_text = child_sync._text
Skip = child_sync.Skip


class FamlyContact:
    def __init__(self, node: dict):
        name = node.get("name") if isinstance(node.get("name"), dict) else {}
        address = node.get("address") if isinstance(node.get("address"), dict) else {}
        self.id = _text(node.get("id"))
        self.first_name = _text(name.get("firstName"))
        self.last_name = _text(name.get("lastName"))
        self.email = _text(node.get("email")).lower()
        phones = [p for p in node.get("phoneNumbers") or [] if isinstance(p, dict) and _text(p.get("value"))]
        self.has_phone = bool(phones)
        self.mobile = next((_text(p["value"]) for p in phones if _text(p.get("phoneType")).upper() == "MOBILE"), "")
        self.work = next((_text(p["value"]) for p in phones if _text(p.get("phoneType")).upper() == "WORK"), "")
        self.street, self.city, self.zip = (_text(address.get(k)) for k in ("street", "city", "zip"))
        self.relation = next((_text(r.get("value")) for r in node.get("records") or []
                              if isinstance(r, dict) and r.get("key") == "RELATION"), "")

    @property
    def parental(self) -> bool:
        return self.relation.casefold() in PARENTAL_RELATIONS

    @property
    def full_name(self) -> str:
        return " ".join(p for p in (self.first_name, self.last_name) if p)


def read_contacts(gql, child_id: str) -> dict:
    """{famly contact id: FamlyContact} for the child (all pages). Raises on a read error."""
    out, cursor = {}, None
    for _ in range(MAX_PAGES):
        body = gql.execute(query_path=QUERY_PATH, variables={"childIds": [child_id], "next": cursor},
                           operation_name=OPERATION)
        listing = (((body or {}).get("data") or {}).get("contacts") or {}).get("list") or {}
        for node in listing.get("result") or []:
            if isinstance(node, dict) and node.get("id"):
                contact = FamlyContact(node)
                out[contact.id] = contact
        cursor = listing.get("next") or None
        if not cursor:
            return out
    raise RuntimeError("contact list did not end")


class DealContact:
    """A HubSpot contact on the deal: its id, the link's labels (typeId, label, category) and its properties
    (memory only, never logged)."""

    def __init__(self, contact_id: str, types: list, props: dict):
        self.id, self.types, self.props = contact_id, types, props

    def emails(self) -> frozenset:
        from actions.onboard_dry_run.links import email_set
        return email_set(self.props.get("email"), self.props.get("hs_additional_emails"))

    def has_type(self, type_id: int) -> bool:
        return any(t.get("typeId") == type_id for t in self.types)


def deal_contacts(hubspot, deal_id: str) -> list:
    return [DealContact(item["id"], item.get("types") or [], hubspot.get_contact(item["id"]))
            for item in hubspot.associations("deal", deal_id, "contact")]


class Matcher:
    """Famly contact -> the ONE HubSpot contact on the deal (HUBSPOT reference first, then email)."""

    def __init__(self, gql, child_id: str, contacts: list, famly_contacts=None):
        from actions.onboard_dry_run.famly_reads import FamlyReads

        self.child_id, self.contacts, self._reads, self._refs = child_id, contacts, FamlyReads(client=gql), None
        self.famly_contacts = famly_contacts or {}

    def _by_reference(self) -> dict:
        if self._refs is None:
            self._refs = {}
            for contact in self.contacts:
                for famly_id in self._reads.contact_ids_by_reference(self.child_id, contact.id):
                    self._refs.setdefault(famly_id, []).append(contact)
        return self._refs

    def _find(self, famly: FamlyContact) -> list:
        from actions.onboard_dry_run.famly_reads import normalise_email

        found = self._by_reference().get(famly.id, [])
        if not found and famly.email:
            found = [c for c in self.contacts if normalise_email(famly.email) in c.emails()]
        return found

    def match(self, famly: FamlyContact) -> DealContact:
        """Exactly one HubSpot contact for this Famly contact, and no OTHER contact on the child matching that
        HubSpot contact too (a duplicated parent in Famly would make two contacts overwrite each other)."""
        found = self._find(famly)
        if len(found) > 1:
            raise Skip("several_hubspot_contacts")
        if not found:
            raise Skip("no_hubspot_contact")
        if any(other.id != famly.id and found[0] in self._find(other) for other in self.famly_contacts.values()):
            raise Skip("several_famly_contacts")
        return found[0]


def _phone(value: str) -> str:
    from actions.onboard.phone import normalise_uk
    return normalise_uk(value) or _text(value)


def _same(prop: str, famly: str, contact: DealContact) -> bool:
    from actions.onboard_dry_run.famly_reads import normalise_email

    hubspot = _text(contact.props.get(prop))
    if prop == "email":
        return normalise_email(famly) in contact.emails()
    if prop in PHONES:
        return bool(hubspot) and _phone(famly) == _phone(hubspot)
    if prop == "zip":
        return famly.replace(" ", "").casefold() == hubspot.replace(" ", "").casefold()
    return famly == hubspot


def differences(famly: FamlyContact, contact: DealContact) -> tuple[dict, list]:
    """({property: Famly value} to PATCH, [properties blank in Famly but set in HubSpot]). Memory only.
    A phone counts as blank only when the Famly contact has no phone at all (one HubSpot number is sent to Famly)."""
    changes, blanks = {}, []
    for prop, attr in FIELDS:
        value = getattr(famly, attr)
        if not value:
            if _text(contact.props.get(prop)) and (prop not in PHONES or not famly.has_phone):
                blanks.append(prop)
            continue
        if not _same(prop, value, contact):
            changes[prop] = value
    return changes, blanks


def record_blanks(famly_id: str, hubspot_id: str, props: list, path: Path = BLANKS_CSV) -> None:
    """Append (date, famly contact id, hubspot contact id, property) rows not already listed. Ids and names of
    properties only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    seen = set()
    if path.exists():
        with path.open(newline="", encoding="utf-8") as handle:
            seen = {(r.get("famly_contact_id"), r.get("hubspot_contact_id"), r.get("property"))
                    for r in csv.DictReader(handle)}
    new = [p for p in props if (famly_id, hubspot_id, p) not in seen]
    if not new:
        return
    write_header = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if write_header:
            writer.writerow(["first_seen", "famly_contact_id", "hubspot_contact_id", "property"])
        for prop in new:
            writer.writerow([date.today().isoformat(), famly_id, hubspot_id, prop])


def _famly_same(prop: str, one: str, other: str) -> bool:
    """Two Famly values for the same HubSpot property, compared as the sync compares them with HubSpot."""
    from actions.onboard_dry_run.famly_reads import normalise_email

    if prop == "email":
        return normalise_email(one) == normalise_email(other)
    if prop in PHONES:
        return _phone(one) == _phone(other)
    if prop == "zip":
        return one.replace(" ", "").casefold() == other.replace(" ", "").casefold()
    return one == other


def sibling_conflict_text(child, deal_id: str, siblings: list, props: list) -> str:
    from actions.onboard import notifier
    from integrations import slack

    name = slack._slack_safe_name(child.full_name) or "a child"
    others = ", ".join(f"{slack._slack_safe_name(c.full_name) or 'a sibling'} (deal {notifier.deal_ref(d)})"
                       for c, d in siblings)
    return (f":warning: *Siblings' Famly contacts differ* for a parent of {name} (deal {notifier.deal_ref(deal_id)})"
            f" and {others}: {', '.join(props)}. HubSpot was left as it is for these; please correct Famly.")


class SiblingCheck:
    """Drew 2026-12-03: a HubSpot contact shared by siblings is only patched where every sibling's Famly contact
    for that parent agrees. Reads the contact's other operations deals (`famly_childid`), each sibling child and its
    contacts; the sibling's Famly contact is the one matching the same HubSpot contact (HUBSPOT reference, else
    email). Raises on a read error (the caller patches nothing). Values stay in memory."""

    def __init__(self, child, deal_id: str, gql, hubspot, mode: str, post, store_path):
        self.child, self.deal_id, self.gql, self.hubspot = child, deal_id, gql, hubspot
        self.mode, self.post, self.store_path = mode, post, store_path
        self._stages = None

    def _sibling_child_ids(self, contact) -> list:
        from actions.onboard_dry_run.derive import norm_stage

        if self._stages is None:
            self._stages = self.hubspot.stage_names()
        out = []
        for item in self.hubspot.associations("contact", contact.id, "deal"):
            other_deal = str(item.get("id") or "")
            if not other_deal or other_deal == str(self.deal_id):
                continue
            deal = self.hubspot.get_deal(other_deal, extra_properties=child_sync.PROPS)
            pipeline = self._stages.get(str(deal.get("dealstage") or ""), ("", ""))[0]
            sibling = _text(deal.get("famly_childid"))
            if norm_stage(pipeline) == child_sync.OPERATIONS_PIPELINE and sibling and sibling != self.child.id:
                out.append((sibling, other_deal))
        return out

    def __call__(self, famly: FamlyContact, contact, changes: dict) -> list:
        """The changed properties a sibling's Famly contact disagrees with (sorted)."""
        attrs = dict(FIELDS)
        conflicts, siblings = set(), []
        for sibling_id, sibling_deal in self._sibling_child_ids(contact):
            sibling_contacts = read_contacts(self.gql, sibling_id)
            matcher = Matcher(self.gql, sibling_id, [contact], sibling_contacts)
            same_parent = [c for c in sibling_contacts.values() if contact in matcher._find(c)]
            found = {prop for c in same_parent for prop, value in changes.items()
                     if getattr(c, attrs[prop]) and not _famly_same(prop, value, getattr(c, attrs[prop]))}
            if found:
                conflicts |= found
                siblings.append((sibling_id, sibling_deal))
        props = sorted(conflicts)
        if props and self.mode == "live" and store.flag_once(self.child.id, f"sibling_conflict:{famly.id}",
                                                             path=self.store_path):
            try:
                named = [(child_sync.read_child(self.gql, s) or _Unnamed(), d) for s, d in siblings]
                self.post(sibling_conflict_text(self.child, self.deal_id, named, props))
            except Exception as exc:  # noqa: BLE001 - Slack never fails the sync
                logger.warning("FAMLY SYNC child=%s sibling flag not posted (%s)", self.child.id, type(exc).__name__)
        elif not props:
            store.clear_flag(self.child.id, f"sibling_conflict:{famly.id}", path=self.store_path)
        return props


class _Unnamed:
    full_name = ""


def sync_contact(famly: FamlyContact | None, matcher: Matcher, mode: str, hubspot, blanks_path: Path,
                 siblings=None):
    """(status, note) for one queued contact. `siblings`: a SiblingCheck (None = no sibling check, tests only)."""
    if famly is None:
        return store.SKIPPED, "contact_not_on_child"
    if not famly.parental:
        return store.SKIPPED, "not_parental"
    try:
        contact = matcher.match(famly)
    except Skip as skip:
        return store.SKIPPED, skip.code
    changes, blanks = differences(famly, contact)
    if blanks:
        try:
            record_blanks(famly.id, contact.id, blanks, blanks_path)
        except OSError as exc:
            logger.warning("FAMLY SYNC contact=%s blanks list not written (%s)", famly.id, type(exc).__name__)
    blank_note = (" blank:" + ",".join(sorted(blanks))) if blanks else ""
    if not changes:
        logger.info("FAMLY SYNC contact=%s hubspot=%s no change%s", famly.id, contact.id, blank_note)
        return store.DONE, "no_change" + blank_note
    conflict_note = ""
    if siblings is not None:
        try:
            conflicts = siblings(famly, contact, changes)
        except Exception as exc:  # noqa: BLE001 - a sibling we cannot read: patch nothing
            logger.warning("FAMLY SYNC contact=%s hubspot=%s sibling check failed (%s)", famly.id, contact.id,
                           type(exc).__name__)
            return store.FAILED, "sibling_check_failed"
        if conflicts:
            conflict_note = " sibling_conflict:" + ",".join(conflicts)
            logger.info("FAMLY SYNC contact=%s hubspot=%s sibling conflict=%s", famly.id, contact.id,
                        ",".join(conflicts))
            changes = {k: v for k, v in changes.items() if k not in conflicts}
            if not changes:
                if mode != "live":   # stays queued: the first live run re-checks and posts the sibling flag
                    return store.DRY_CHECKED, f"{store.DRY_NOTE_PREFIX}no_change{conflict_note}{blank_note}"
                return store.DONE, ("no_change" + conflict_note + blank_note).strip()
    fields = ",".join(sorted(changes))
    blank_note = conflict_note + blank_note
    if mode != "live":
        logger.info("FAMLY SYNC contact=%s hubspot=%s dry would patch=%s%s", famly.id, contact.id, fields, blank_note)
        return store.DRY_CHECKED, f"{store.DRY_NOTE_PREFIX}{fields}{blank_note}"   # stays queued for live
    try:
        hubspot.write_contact_details(contact.id, changes)
    except Exception as exc:  # noqa: BLE001 - one PATCH, never retried
        logger.warning("FAMLY SYNC contact=%s hubspot=%s patch failed (%s) fields=%s",
                       famly.id, contact.id, type(exc).__name__, fields)
        return store.FAILED, f"patch_failed:{fields}"
    logger.info("FAMLY SYNC contact=%s hubspot=%s patched=%s%s", famly.id, contact.id, fields, blank_note)
    return store.DONE, f"patched:{fields}{blank_note}"


# --------------------------------------------------------------------------- #
# Bill payer label
# --------------------------------------------------------------------------- #
def _label_type(hubspot) -> dict:
    from actions.onboard_dry_run.links import load_labels

    found = {i["typeId"]: i for i in load_labels(hubspot).bill_payer_deal_side if isinstance(i.get("typeId"), int)}
    if len(found) != 1:
        raise Skip("bill_payer_label_not_found")
    return next(iter(found.values()))


def several_payers_text(child, deal_id: str) -> str:
    from actions.onboard import notifier
    from integrations import slack

    name = slack._slack_safe_name(child.full_name) or "A child"
    return (f":warning: *Several bill payers in Famly* for {name} (deal {notifier.deal_ref(deal_id)}). "
            "HubSpot's Bill Payer label was left as it is. Please check who pays.")


def partial_text(child, deal_id: str) -> str:
    from actions.onboard import notifier
    from integrations import slack

    name = slack._slack_safe_name(child.full_name) or "a child"
    return (f":warning: *Bill Payer label removed but not set* in HubSpot for {name} (deal "
            f"{notifier.deal_ref(deal_id)}): the deal has no Bill Payer now. Please set it on Famly's bill payer.")


def moved_text(child, famly: FamlyContact, deal_id: str) -> str:
    from actions.onboard import notifier
    from integrations import slack

    child_name = slack._slack_safe_name(child.full_name) or "a child"
    payer = slack._slack_safe_name(famly.full_name) or "the Famly bill payer"
    return (f"Bill Payer label moved in HubSpot to {payer} for {child_name} (deal {notifier.deal_ref(deal_id)}), "
            "to match Famly's bill payer.")


def bill_payer(child, deal_id: str, deal: dict, famly_contacts: dict, matcher: Matcher, mode: str, hubspot,
               scan_payers, post, store_path, move_label: bool = True) -> str:
    """A code for the child's bill payer label. Raises nothing for a Famly/HubSpot problem: it becomes a code.
    `move_label` False (the one-off backfill, Drew 2026-12-03): never moves the label, only says what would."""
    from actions.onboard_dry_run import bill_payers as payers_mod
    from actions.onboard_dry_run.derive import Hold, site_for_location
    from actions.onboard_dry_run.famly_reads import normalise_email

    try:
        _code, site_id = site_for_location(deal.get("location_of_interest"))
    except Hold:
        return "bill_payer_site_unknown"
    payers = scan_payers(site_id)
    if payers is None:
        return "bill_payer_scan_failed"
    billing = [p for p in payers if payers_mod.bills_the_child(p, child.id)]
    if len(billing) > 1:
        # Live only (like every Slack post here): a dry run neither posts nor records the flag.
        if mode == "live" and store.flag_once(child.id, SEVERAL_PAYERS, path=store_path):
            try:
                post(several_payers_text(child, deal_id))
            except Exception as exc:  # noqa: BLE001 - Slack never fails the sync
                logger.warning("FAMLY SYNC child=%s payer flag not posted (%s)", child.id, type(exc).__name__)
        return SEVERAL_PAYERS
    store.clear_flag(child.id, SEVERAL_PAYERS, path=store_path)
    if not billing:
        return "no_famly_payer"
    email = normalise_email(billing[0].email)
    on_child = [c for c in famly_contacts.values() if email and normalise_email(c.email) == email]
    if len(on_child) != 1:
        return "bill_payer_contact_ambiguous" if on_child else "bill_payer_contact_not_on_child"
    payer = on_child[0]
    if not payer.parental:
        return "bill_payer_not_parental"
    try:
        target = matcher.match(payer)
        label = _label_type(hubspot)
    except Skip as skip:
        return f"bill_payer_{skip.code}" if not skip.code.startswith("bill_payer") else skip.code
    others = [c for c in matcher.contacts if c is not target and c.has_type(label["typeId"])]
    if target.has_type(label["typeId"]) and not others:
        return "bill_payer_label_ok"
    if mode != "live" or not bill_payer_enabled() or not move_label:
        logger.info("FAMLY SYNC child=%s deal=%s would move bill payer label to hubspot=%s (from %s)",
                    child.id, deal_id, target.id, ",".join(c.id for c in others) or "none")
        return PAYER_WOULD_MOVE
    # HubSpot allows ONE Bill Payer contact per deal (the label's maxToObjectIds is 1, seen live 2026-12-03), so the
    # old payer's label comes off FIRST, then the new payer's goes on. One call each, never retried.
    removed = 0
    try:
        for other in others:
            hubspot.remove_bill_payer_label(deal_id, other.id, label)
            removed += 1
    except Exception as exc:  # noqa: BLE001 - a removal failed: nothing is added
        logger.warning("FAMLY SYNC child=%s deal=%s bill payer label removal failed (%s) removed=%d",
                       child.id, deal_id, type(exc).__name__, removed)
        return "bill_payer_label_write_failed"
    try:
        if not target.has_type(label["typeId"]):
            hubspot.add_bill_payer_label(deal_id, target.id, label, keep_types=target.types)
    except Exception as exc:  # noqa: BLE001
        logger.warning("FAMLY SYNC child=%s deal=%s bill payer label add failed (%s) removed=%d",
                       child.id, deal_id, type(exc).__name__, removed)
        if removed:
            try:   # the old payer lost the label and the new one did not get it: a person sets it
                post(partial_text(child, deal_id))
            except Exception as post_exc:  # noqa: BLE001
                logger.warning("FAMLY SYNC child=%s unset flag not posted (%s)", child.id,
                               type(post_exc).__name__)
        return "bill_payer_label_write_failed"
    try:
        after = {item["id"]: item.get("types") or [] for item in hubspot.associations("deal", deal_id, "contact")}
    except Exception as exc:  # noqa: BLE001
        logger.warning("FAMLY SYNC child=%s deal=%s label read back failed (%s)", child.id, deal_id,
                       type(exc).__name__)
        return "bill_payer_label_unconfirmed"
    labelled = sorted(cid for cid, types in after.items() if any(t.get("typeId") == label["typeId"] for t in types))
    if labelled != [target.id]:
        logger.warning("FAMLY SYNC child=%s deal=%s label read back mismatch", child.id, deal_id)
        return "bill_payer_label_readback_mismatch"
    logger.info("FAMLY SYNC child=%s deal=%s bill payer label moved to hubspot=%s", child.id, deal_id, target.id)
    try:
        post(moved_text(child, payer, deal_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("FAMLY SYNC child=%s label move not posted (%s)", child.id, type(exc).__name__)
    return "bill_payer_label_moved"


# --------------------------------------------------------------------------- #
# One child, then the drain
# --------------------------------------------------------------------------- #
def sync_child_contacts(child_id: str, contact_ids: list, mode: str, gql, hubspot, registry_deals, scan_payers,
                        post, store_path, blanks_path, move_label: bool = True) -> dict:
    """{contact id: (status, note)}. One child read, one contacts read, one deal read for every queued contact.
    `move_label` False: the Bill Payer label is never moved (the backfill)."""
    def every(status, note):
        return {c: (status, note) for c in contact_ids}

    try:
        child = child_sync.read_child(gql, child_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("FAMLY SYNC child=%s famly read failed (%s)", child_id, type(exc).__name__)
        return every(store.FAILED, "famly_read_failed")
    if child is None:
        return every(store.SKIPPED, "child_not_in_famly")
    try:
        deal_id, deal = child_sync.find_deal(child, _DealProps(hubspot), registry_deals)
    except Skip as skip:
        logger.info("FAMLY SYNC child=%s contacts skipped code=%s", child_id, skip.code)
        return every(store.SKIPPED, skip.code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("FAMLY SYNC child=%s deal lookup failed (%s)", child_id, type(exc).__name__)
        return every(store.FAILED, "deal_lookup_failed")
    try:
        famly_contacts = read_contacts(gql, child_id)
        matcher = Matcher(gql, child_id, deal_contacts(hubspot, deal_id), famly_contacts)
        matcher._by_reference()
    except Exception as exc:  # noqa: BLE001
        logger.warning("FAMLY SYNC child=%s contacts read failed (%s)", child_id, type(exc).__name__)
        return every(store.FAILED, "contacts_read_failed")

    siblings = SiblingCheck(child, deal_id, gql, hubspot, mode, post, store_path)
    out = {c: sync_contact(famly_contacts.get(c), matcher, mode, hubspot, blanks_path, siblings)
           for c in contact_ids}
    try:
        payer_code = bill_payer(child, deal_id, deal, famly_contacts, matcher, mode, hubspot, scan_payers, post,
                                store_path, move_label=move_label)
    except Exception as exc:  # noqa: BLE001
        logger.warning("FAMLY SYNC child=%s bill payer check failed (%s)", child_id, type(exc).__name__)
        payer_code = "bill_payer_check_failed"
    logger.info("FAMLY SYNC child=%s deal=%s bill payer=%s", child_id, deal_id, payer_code)
    # A dry run where the label would move keeps the child's finished contacts queued for live too (Drew
    # 2026-12-03). In live with FAMLY_SYNC_BILL_PAYER off the label never moves, so the events finish.
    hold = mode != "live" and payer_code == PAYER_WOULD_MOVE
    results = {}
    for c, (status, note) in out.items():
        if hold and status == store.DONE:
            status, note = store.DRY_CHECKED, f"{store.DRY_NOTE_PREFIX}{note}"
        results[c] = (status, f"{note} bp:{payer_code}"[:200])
    return results


class _DealProps:
    """child_sync.find_deal reads the deal through `get_deal(id, extra_properties)`: add the deal's location."""

    def __init__(self, hubspot):
        self._hubspot = hubspot

    def stage_names(self):
        return self._hubspot.stage_names()

    def get_deal(self, deal_id, extra_properties=()):
        return self._hubspot.get_deal(deal_id, extra_properties=tuple(dict.fromkeys((*extra_properties,
                                                                                      *DEAL_PROPS))))


def drain(limit: int = 200, mode: str = "dry", gql=None, hubspot=None, registry_deals=None, scan_payers=None,
          post=None, store_path=None, blanks_path: Path = BLANKS_CSV) -> dict:
    """Queued Contact events once (the caller holds the sync lock). Counts by status."""
    events = store.queued_events(CONTACT_OBJECT, limit=limit, path=store_path, unchecked_only=(mode != "live"))
    by_child: dict = {}
    missing = []
    for event in events:
        if event["child_id"] and event["contact_id"]:
            by_child.setdefault(event["child_id"], {}).setdefault(event["contact_id"], []).append(event["event_id"])
        else:
            missing.append(event["event_id"])
    if missing:
        store.finish(missing, store.SKIPPED, "no_child_or_contact_id", path=store_path)
    if not by_child:
        return {"contacts": 0, "no_ids": len(missing)}

    if gql is None:
        from integrations.child_lookup import _public_client
        gql = _public_client(timeout=30)
    if hubspot is None:
        from core.hubspot import HubSpotDealWriter
        hubspot = HubSpotDealWriter()
    if registry_deals is None:
        from actions.registry.lookup import operations_deals as registry_deals
    if scan_payers is None:
        from actions.onboard_dry_run.famly_reads import FamlyReads
        scan_payers = FamlyReads(client=gql).bill_payers
    if post is None:
        from integrations.slack import post_notice as post

    counts: dict = {}
    for child_id, by_contact in by_child.items():
        results = sync_child_contacts(child_id, list(by_contact), mode, gql, hubspot, registry_deals, scan_payers,
                                      post, store_path, blanks_path)
        for contact_id, event_ids in by_contact.items():
            status, note = results[contact_id]
            if status == store.DRY_CHECKED:
                store.mark_dry_checked(event_ids, note, path=store_path)
            else:
                store.finish(event_ids, status, note, path=store_path)
            counts[status] = counts.get(status, 0) + 1
    return {"contacts": sum(len(c) for c in by_child.values()), "no_ids": len(missing), **counts}
