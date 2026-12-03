"""Famly -> HubSpot child sync (Drew 2026-12-02: Famly owns the child's personal data).

For each child with queued `Child` webhook events (store.py) the worker RE-READS the child from Famly (the webhook
is only a hint) and finds the child's OPERATIONS deal, never an ad hoc or other deal and never a guess:
  1. the child's HUBSPOT references in Famly that are operations deals: exactly one is used;
  2. none: the children registry's operations deals for the child: exactly one is used;
  then the deal's `famly_childid`, when set, must be this child, and the registry must not name a different
  operations deal. Anything else skips the child with a code.
It compares first name, last name, date of birth and URN and PATCHes ONLY the fields that differ, in ONE request,
never retried (HubSpotDealWriter.write_child_details). Equal values send nothing (loop safety: our own writes echo
back as webhooks). A field that is blank in Famly but set in HubSpot is never cleared: it is skipped and listed in
reports/famly_sync_blanks.csv (ids and property names only) for a future data-cleaning page. A changed date of
birth posts a Slack flag (child name + deal link; never the date).

FAMLY_SYNC_MODE: off = nothing runs; dry = read and compare, log the property names that would change, no PATCH,
no Slack; live = PATCH. A dry run that WOULD patch leaves the child's events queued (note `dry:<properties>`) so
the first live run syncs them (Drew 2026-12-03); later dry runs skip those events and look only at new ones. No
change, skips and failures finish in dry exactly as in live. `child_full_name` is not synced (may hold a middle
name, Drew 2026-12-03); the deal's `child_date_of_birth` is still written (Drew 2026-12-03). Logs and the events table carry ids, codes and property names only.
"""

import csv
import logging
import re
from datetime import date, datetime, timezone
from pathlib import Path

from . import store, web

logger = logging.getLogger(__name__)

CHILD_OBJECT = "Child"
QUERY_PATH = Path(__file__).with_name("sync_child.graphql")
OPERATION = "FamlySyncChild"
BLANKS_CSV = Path("reports") / "famly_sync_blanks.csv"
OPERATIONS_PIPELINE = "operations"
FIELDS = (("child_first_name", "first_name"), ("child_last_name", "last_name"),
          ("child_date_of_birth", "dob"), ("child_urn", "urn"))
DOB = "child_date_of_birth"
PROPS = tuple(p for p, _ in FIELDS) + ("famly_childid", "dealstage")
LOCK_NAME = "famly_sync.lock"
URN = "child_urn"


class FamlyChild:
    def __init__(self, child_id: str, node: dict):
        name = node.get("name") if isinstance(node.get("name"), dict) else {}
        self.id = child_id
        self.first_name = _text(name.get("firstName"))
        self.last_name = _text(name.get("lastName"))
        self.dob = _text(node.get("birthday"))[:10]
        self.urn = _text(node.get("externalId"))
        self.deal_refs = list(dict.fromkeys(
            _text(r.get("foreignId")) for r in node.get("externalSystemsReferences") or []
            if isinstance(r, dict) and _text(r.get("system")).upper() == "HUBSPOT" and _text(r.get("foreignId"))))

    @property
    def full_name(self) -> str:
        return " ".join(p for p in (self.first_name, self.last_name) if p)


def _text(value) -> str:
    return " ".join(str(value or "").split())


def hubspot_dob(value) -> str:
    """HubSpot's date as YYYY-MM-DD: an ISO date (or datetime) or epoch milliseconds; '' when unreadable."""
    text = _text(value)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", text):
        return text[:10]
    if re.fullmatch(r"-?\d{9,14}", text):
        return datetime.fromtimestamp(int(text) / 1000, tz=timezone.utc).date().isoformat()
    return ""


def _same(prop: str, famly: str, hubspot: str) -> bool:
    if prop == DOB:
        return famly == hubspot_dob(hubspot)
    if prop == URN:
        return famly.casefold() == _text(hubspot).casefold()
    return famly == _text(hubspot)


def differences(child: FamlyChild, deal: dict) -> tuple[dict, list]:
    """({property: Famly value} to PATCH, [properties blank in Famly but set in HubSpot]). Memory only."""
    changes, blanks = {}, []
    for prop, attr in FIELDS:
        famly, hubspot = getattr(child, attr), deal.get(prop)
        if not famly:
            if _text(hubspot):
                blanks.append(prop)
            continue
        if not _same(prop, famly, hubspot):
            changes[prop] = famly
    return changes, blanks


def read_child(gql, child_id: str) -> FamlyChild | None:
    """The child from Famly's public API, or None when Famly returns no row for this id. Raises on a read error."""
    body = gql.execute(query_path=QUERY_PATH, variables={"childIds": [child_id]}, operation_name=OPERATION)
    rows = ((((body or {}).get("data") or {}).get("children") or {}).get("listByChildIds") or {}).get("result") or []
    for node in rows:
        if isinstance(node, dict) and str(node.get("id") or "") == child_id:
            return FamlyChild(child_id, node)
    return None


class Skip(Exception):
    """The child cannot be synced safely; `code` says why (ids and codes only)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def find_deal(child: FamlyChild, hubspot, registry_deals) -> tuple[str, dict]:
    """(deal id, deal) for the child's ONE operations deal, else Skip."""
    from actions.onboard_dry_run.derive import norm_stage

    stages = hubspot.stage_names()

    def operations_deal(deal_id: str) -> dict | None:
        try:
            deal = hubspot.get_deal(deal_id, extra_properties=PROPS)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status_code", None) == 404:
                return None
            raise
        pipeline = stages.get(str(deal.get("dealstage") or ""), ("", ""))[0]
        return deal if norm_stage(pipeline) == OPERATIONS_PIPELINE else None

    registry = [str(d) for d in registry_deals(child.id)]
    if len(registry) > 1:
        raise Skip("several_operations_deals")
    found = {d: deal for d in child.deal_refs if (deal := operations_deal(d)) is not None}
    if len(found) > 1:
        raise Skip("several_operations_deals")
    if found:
        deal_id, deal = next(iter(found.items()))
        if registry and deal_id not in registry:
            raise Skip("registry_names_another_deal")
    else:
        if not registry:
            raise Skip("no_operations_deal")
        deal_id, deal = registry[0], operations_deal(registry[0])
        if deal is None:
            raise Skip("registry_deal_not_operations")
    recorded = _text(deal.get("famly_childid"))
    if recorded and recorded != child.id:
        raise Skip("deal_points_at_another_child")
    return deal_id, deal


def record_blanks(child_id: str, deal_id: str, props: list, path: Path = BLANKS_CSV) -> None:
    """Append (date, child id, deal id, property) rows not already listed. Ids and property names only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    seen = set()
    if path.exists():
        with path.open(newline="", encoding="utf-8") as handle:
            seen = {(r.get("child_id"), r.get("deal_id"), r.get("property")) for r in csv.DictReader(handle)}
    new = [p for p in props if (child_id, deal_id, p) not in seen]
    if not new:
        return
    write_header = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if write_header:
            writer.writerow(["first_seen", "child_id", "deal_id", "property"])
        for prop in new:
            writer.writerow([date.today().isoformat(), child_id, deal_id, prop])


def dob_flag_text(child: FamlyChild, deal_id: str) -> str:
    from actions.onboard import notifier
    from integrations import slack

    name = slack._slack_safe_name(child.full_name) or "A child"
    return (f":warning: *Date of birth changed in Famly* for {name} (deal {notifier.deal_ref(deal_id)}). "
            "HubSpot's deal now has Famly's date. Please check the child's funding, fees and age-based plans.")


def sync_child(child_id: str, mode: str, gql, hubspot, registry_deals, post, blanks_path: Path = BLANKS_CSV,
               found: dict | None = None):
    """(status, note) for one child. Never raises for a Famly/HubSpot problem: it becomes `failed` with a code.
    `found` (the backfill's report): gets the deal id used, when one was found."""
    try:
        child = read_child(gql, child_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("FAMLY SYNC child=%s famly read failed (%s)", child_id, type(exc).__name__)
        return store.FAILED, "famly_read_failed"
    if child is None:
        return store.SKIPPED, "child_not_in_famly"
    if found is not None:
        found["name"] = child.full_name
    try:
        deal_id, deal = find_deal(child, hubspot, registry_deals)
        if found is not None:
            found["deal_id"] = deal_id
    except Skip as skip:
        logger.info("FAMLY SYNC child=%s skipped code=%s", child_id, skip.code)
        return store.SKIPPED, skip.code
    except Exception as exc:  # noqa: BLE001
        logger.warning("FAMLY SYNC child=%s deal lookup failed (%s)", child_id, type(exc).__name__)
        return store.FAILED, "deal_lookup_failed"

    changes, blanks = differences(child, deal)
    if blanks:
        try:
            record_blanks(child_id, deal_id, blanks, blanks_path)
        except OSError as exc:
            logger.warning("FAMLY SYNC child=%s blanks list not written (%s)", child_id, type(exc).__name__)
    fields = ",".join(sorted(changes))
    blank_note = (" blank:" + ",".join(sorted(blanks))) if blanks else ""
    if not changes:
        logger.info("FAMLY SYNC child=%s deal=%s no change%s", child_id, deal_id, blank_note)
        return store.DONE, "no_change" + blank_note
    if mode != "live":
        logger.info("FAMLY SYNC child=%s deal=%s dry would patch=%s%s", child_id, deal_id, fields, blank_note)
        return store.DRY_CHECKED, f"{store.DRY_NOTE_PREFIX}{fields}{blank_note}"   # stays queued for live
    try:
        hubspot.write_child_details(deal_id, changes)
    except Exception as exc:  # noqa: BLE001 - one PATCH, never retried
        logger.warning("FAMLY SYNC child=%s deal=%s patch failed (%s) fields=%s",
                       child_id, deal_id, type(exc).__name__, fields)
        return store.FAILED, f"patch_failed:{fields}"
    logger.info("FAMLY SYNC child=%s deal=%s patched=%s%s", child_id, deal_id, fields, blank_note)
    if DOB in changes:
        try:
            post(dob_flag_text(child, deal_id))
        except Exception as exc:  # noqa: BLE001 - Slack never fails the sync
            logger.warning("FAMLY SYNC child=%s dob flag not posted (%s)", child_id, type(exc).__name__)
    return store.DONE, f"patched:{fields}{blank_note}"


def run(limit: int = 200, mode: str | None = None, gql=None, hubspot=None, registry_deals=None, post=None,
        store_path=None, blanks_path: Path = BLANKS_CSV, then=None) -> dict:
    """Drain queued Child events once: one Famly read and at most one PATCH per child. Counts by status.
    `then(limit=, mode=, store_path=)`: a further drain run under the same lock (famly-sync-run: the contact sync);
    its counts go under "contacts"."""
    mode = mode or web.sync_mode()
    if mode == "off":
        return {"mode": mode, "children": 0}
    import fcntl
    lock_path = Path(store_path or store.store_path()).with_name(LOCK_NAME)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            logger.info("FAMLY SYNC another run holds the lock; nothing done")
            return {"mode": mode, "children": 0, "locked": True}
        out = _drain(limit, mode, gql, hubspot, registry_deals, post, store_path, blanks_path)
        if then is not None:
            out["contacts"] = then(limit=limit, mode=mode, store_path=store_path)
        return out


def _drain(limit, mode, gql, hubspot, registry_deals, post, store_path, blanks_path) -> dict:
    events = store.queued_events(CHILD_OBJECT, limit=limit, path=store_path, unchecked_only=(mode != "live"))
    by_child: dict = {}
    no_child = []
    for event in events:
        if event["child_id"]:
            by_child.setdefault(event["child_id"], []).append(event["event_id"])
        else:
            no_child.append(event["event_id"])
    if no_child:
        store.finish(no_child, store.SKIPPED, "no_child_id", path=store_path)
    if not by_child:
        return {"mode": mode, "children": 0, "no_child_id": len(no_child)}

    if gql is None:
        from integrations.child_lookup import _public_client
        gql = _public_client(timeout=30)
    if hubspot is None:
        from core.hubspot import HubSpotDealWriter
        hubspot = HubSpotDealWriter()
    if registry_deals is None:
        from actions.registry.lookup import operations_deals as registry_deals
    if post is None:
        from integrations.slack import post_notice as post

    counts: dict = {}
    for child_id, event_ids in by_child.items():
        status, note = sync_child(child_id, mode, gql, hubspot, registry_deals, post, blanks_path)
        if status == store.DRY_CHECKED:
            store.mark_dry_checked(event_ids, note, path=store_path)
        else:
            store.finish(event_ids, status, note, path=store_path)
        counts[status] = counts.get(status, 0) + 1
    return {"mode": mode, "children": len(by_child), "no_child_id": len(no_child), **counts}
