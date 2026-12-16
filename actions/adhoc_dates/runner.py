"""adhoc-leave-dates: nightly, keep ad hoc children's leave dates and "Ad Hoc Only" tag right (rules.py).

Reads: every purchase (rejected ones dropped) and the children lists per nursery; then per child with an approved ad
hoc session their plans, active dates, tags and registry deals. A failed, partial or odd list read stops the run before
a write; a failed child read skips that child (an issue). Just before a child's writes everything about them is read
again (purchases too) and nothing is sent unless it leads to the same decision: the other workers do not share our lock.
Writes, only with confirm AND ADHOC_LEAVE_DATES=live, each sent ONCE and settled by a read, never retried:
  dates  EditChildActiveDates: the start exactly as read; endInfo with the reason and note already there (else "Other",
         "Ad hoc only."), or no endInfo to remove the leave date.
  tag    actions/adhoc/writes.FamlyWriter.tag; removed by actions/onboard/join_writes.JoinWriter.untag.
More than MAX_CHANGES children to change = nothing is written (something is wrong, or --max-changes is needed).
Names: terminal and Slack only. Logs carry child ids and codes. State (var/adhoc_dates_issues.json): ids and codes of
issues already posted, so Slack hears about each once.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from actions.adhoc import writes
from actions.adhoc_requests import reads
from actions.onboard.join_writes import DATES_OP, DATES_QUERY, REASON_OTHER_ID, TAG_ABSENT, TAG_REMOVED, JoinWriter
from core.worker_loop import file_lock

from . import rules

logger = logging.getLogger(__name__)
HERE = Path(__file__).parent
LIST_QUERY, ACTIVE_DATES_QUERY = HERE / "children_list.graphql", HERE / "read_active_dates.graphql"
PURCHASES_QUERY = HERE / "purchases.graphql"
VAR = HERE.parents[1] / "var"
LOCK_PATH, STATE_PATH = VAR / "adhoc_dates.lock", VAR / "adhoc_dates_issues.json"
STATUSES = ["CURRENT", "WITH_AN_END_DATE", "UPCOMING", "WITHDRAWN"]
MAX_PAGES = 100
MAX_CHANGES = 30
NOTE = "Ad hoc only."
CHILD_URL = "https://app.famly.co/#/account/childProfile/{}/activity"

TAGGED, UNTAGGED, END_SET, END_CLEARED = "tag_added", "tag_removed", "leave_date_set", "leave_date_cleared"
UNTAG_FAILED = "tag_not_removed"
TAG_FAILED, DATES_FAILED, CHILD_CHANGED, READ_FAILED = ("tag_failed", "leave_date_failed", "changed_since_read",
                                                        "read_failed")
NOT_LISTED, TWO_NURSERIES = "not_in_a_nursery_list", "in_two_nursery_lists"
TEXT = {
    TAG_FAILED: "the Ad Hoc Only tag could not be added",
    UNTAG_FAILED: "the Ad Hoc Only tag could not be removed",
    DATES_FAILED: "the leave date could not be confirmed in Famly",
    CHILD_CHANGED: "the child changed while this ran, so nothing more was sent; tried again the next night",
    NOT_LISTED: "has ad hoc sessions but is in no nursery's child list",
    TWO_NURSERIES: "is in two nurseries' child lists",
    READ_FAILED: "the child's details could not be read",
    rules.PLAN_AND_LATER_SESSION: "has a plan, and an ad hoc session after their leave date",
    rules.AWAITING_PLAN: "has a nursery deal but no plan in Famly yet, so not treated as ad hoc only",
    rules.NOT_IN_REGISTRY: "is not in the children registry yet, so may have a nursery deal",
    rules.NO_TAG: "could not be tagged: the nursery has no Ad Hoc Only tag in Famly, or more than one",
    rules.NO_START: "has no start date in Famly",
    rules.BEFORE_START: "has an ad hoc session before their start date",
}


def live() -> bool:
    return os.environ.get("ADHOC_LEAVE_DATES", "").strip().lower() == "live"


def _date(value) -> date | None:
    return date.fromisoformat(str(value)[:10]) if value else None


class Famly:
    """The reads and the dates write. `gql` is the INTERNAL GraphQL client, `rest` the REST client."""

    def __init__(self, gql, rest, operations_deal):
        self.gql, self.rest = gql, rest
        self.operations_deal = operations_deal
        self.writer = writes.FamlyWriter(gql, rest)
        self.untag = JoinWriter(gql, rest).untag
        self._tag_ids: dict = {}

    def sessions(self, child_id: str | None = None) -> tuple[dict, dict]:
        """({child id: approved session days}, {child id: pending ones}) for every nursery, or for one child.
        Strict: raises on anything missing or odd, and reads on until Famly gives no cursor."""
        scopes = [{"childIds": [child_id]}] if child_id else [{"institutionSetIds": [i]} for _, i in reads.sites()]
        if not scopes:
            raise reads.IncompleteRead("no nursery in the catalogue")
        approved, pending, seen = {}, {}, set()
        for scope in scopes:
            cursor = None
            for _ in range(MAX_PAGES):
                body = self.gql.execute(query_path=PURCHASES_QUERY, operation_name="AdhocDatesPurchases", variables={
                    **scope, "count": reads.PAGE_SIZE, "ordering": "ByCreation", "after": cursor})
                page = body["data"]["finance"]["purchases"]["filter"]
                if not isinstance(page["purchases"], list):
                    raise reads.IncompleteRead("a page without purchases")
                for p in page["purchases"]:
                    if p["id"] in seen or p["rejectedAt"]:
                        continue
                    seen.add(p["id"])
                    days = [date.fromisoformat(b["purchaseDate"][:10]) for b in p["sessionBookings"]]
                    if days:
                        (approved if p["approvedAt"] else pending).setdefault(p["child"]["id"], []).extend(days)
                last, cursor = cursor, page["cursor"]
                if not cursor:
                    break
                if cursor == last:
                    raise reads.IncompleteRead("the cursor did not move")
            else:
                raise reads.IncompleteRead("too many pages of purchases")
        return approved, pending

    def children(self) -> dict:
        """{child id: (site id, site label, name, test child)} for every nursery. Site id None = in two nurseries."""
        out = {}
        for label, site_id in reads.sites():
            for c in self._list(site_id):
                twice = c["id"] in out and out[c["id"]][0] != site_id
                out[c["id"]] = (None if twice else site_id, label, (c.get("name") or {}).get("fullName") or "",
                                c["isTestChild"])
        return out

    def carrying_tag(self) -> set:
        """Ids of every child carrying their nursery's "Ad Hoc Only" tag."""
        return {c["id"] for _, site_id in reads.sites() if (tag_id := self.tag_id(site_id))
                for c in self._list(site_id, tagIds=[tag_id])}

    def _list(self, site_id: str, **extra) -> list:
        out, cursor = [], None
        for _ in range(MAX_PAGES):
            body = self.gql.execute(query_path=LIST_QUERY, operation_name="AdhocDatesChildrenList", variables={
                "siteId": site_id, "filter": {"enrollmentStatuses": STATUSES, **extra}, "limit": 100, "cursor": cursor})
            page = body["data"]["childrenList"]
            out.extend(page["children"])
            cursor = page["next"]
            if not cursor:
                return out
        raise reads.IncompleteRead("too many pages of children")

    def tag_id(self, site_id: str) -> str | None:
        if site_id not in self._tag_ids:
            self._tag_ids[site_id] = self.writer.tag_id_for(site_id)
        return self._tag_ids[site_id]

    def plans(self, child_id: str) -> list:
        from actions.read_child_plans import runner as plans_runner
        result = plans_runner.run(child_id, client=self.rest)
        if not isinstance(result.raw, dict) or not isinstance(result.raw.get("plans"), list):
            raise ValueError("plans not readable")        # never taken as "no plans"
        plans = result.plans
        if any(not p.from_ for p in plans):
            raise ValueError("plan without a start")
        return [(_date(p.from_), _date(p.to)) for p in plans]

    def active_dates(self, child_id: str) -> dict:
        body = self.gql.execute(query_path=ACTIVE_DATES_QUERY, operation_name="AdhocDatesActiveDates",
                                variables={"childId": child_id})
        return body["data"]["attendance"]["childActiveDates"]["readChildActiveDates"]

    def tagged(self, child_id: str, site_id: str) -> bool | None:
        tag_id = self.tag_id(site_id)
        if tag_id is None:
            return None
        summary = self.writer.summary(child_id)
        if not isinstance(summary.get("tags"), list):
            raise ValueError("tags not readable")
        return tag_id in {t.get("tagId") for t in summary["tags"] if isinstance(t, dict)}

    def facts(self, child_id: str, site_id: str, approved: list, pending: list) -> tuple[rules.Facts, dict]:
        """Everything the rules need about one child, and the active dates as read. Raises if anything is unreadable."""
        seen = self.active_dates(child_id)
        if seen["endInfo"] and not seen["endInfo"].get("endDate"):
            raise ValueError("end info without a leave date")     # never taken as "no leave date"
        return rules.Facts(
            start=_date(seen["startDate"]), end=_date((seen["endInfo"] or {}).get("endDate")),
            plans=self.plans(child_id), approved=approved, pending=pending, tagged=self.tagged(child_id, site_id),
            operations_deal=self.operations_deal(child_id)), seen

    def write_end(self, child_id: str, seen: dict, end: date | None) -> str:
        """Set (or, with None, remove) the leave date if the child's dates are still exactly as `seen`."""
        try:
            if self.active_dates(child_id) != seen:
                return CHILD_CHANGED
        except Exception:  # noqa: BLE001
            return READ_FAILED
        start = str(seen["startDate"])[:10]
        dates: dict = {"startDate": start}
        if end is not None:
            assert date.fromisoformat(start) <= end
            old = seen.get("endInfo") or {}
            dates["endInfo"] = {"endDate": end.isoformat(),
                                "reasonForLeavingId": (old.get("reasonForLeaving") or {}).get("id") or REASON_OTHER_ID,
                                "additionalInfo": (old.get("additionalInfo") or "") if old else NOTE}
        try:
            self.gql.execute(query_path=DATES_QUERY, operation_name=DATES_OP,
                             variables={"childId": child_id, "isParent": False, "childActiveDates": dates})
        except Exception as exc:  # noqa: BLE001 - settled by the read below, never re-sent
            logger.warning("ADHOC DATES child=%s sent with error %s", child_id, type(exc).__name__)
        try:
            after = self.active_dates(child_id)
            ok = (str(after["startDate"])[:10] == start
                  and _date((after.get("endInfo") or {}).get("endDate")) == end)
        except Exception:  # noqa: BLE001
            return DATES_FAILED
        return (END_SET if end else END_CLEARED) if ok else DATES_FAILED


def build(famly: Famly, today: date) -> list[dict]:
    """One row per child with something to change or look at. Raises if a list read fails."""
    approved, pending = famly.sessions()
    children = famly.children()
    rows = []
    for child_id in sorted(set(approved) | famly.carrying_tag()):
        site_id, label, name, test = children.get(child_id) or (None, "?", "", False)
        if test:
            continue
        row = {"childId": child_id, "siteId": site_id, "site": label, "name": name, "seen": None, "leave": None,
               "results": []}
        if site_id is None:
            rows.append({**row, "decision": rules.Decision(
                issues=[TWO_NURSERIES if child_id in children else NOT_LISTED])})
            continue
        try:
            facts, seen = famly.facts(child_id, site_id, approved.get(child_id, []), pending.get(child_id, []))
        except Exception as exc:  # noqa: BLE001 - error text can carry a body
            logger.warning("ADHOC DATES child=%s read failed: %s", child_id, type(exc).__name__)
            rows.append({**row, "decision": rules.Decision(issues=[READ_FAILED])})
            continue
        decision = rules.decide(facts, today)
        if decision.changes or decision.issues:
            rows.append({**row, "seen": seen, "decision": decision, "leave": facts.end})
    return sorted(rows, key=lambda r: (r["site"], r["name"]))


def _unchanged(famly: Famly, row: dict, today: date) -> str | None:
    """None when a fresh read of the child gives the same dates and decision, else the code to record."""
    child_id = row["childId"]
    try:
        approved, pending = famly.sessions(child_id)
        facts, seen = famly.facts(child_id, row["siteId"], approved.get(child_id, []), pending.get(child_id, []))
        return None if seen == row["seen"] and rules.decide(facts, today) == row["decision"] else CHILD_CHANGED
    except Exception as exc:  # noqa: BLE001 - error text can carry a body
        logger.warning("ADHOC DATES child=%s second read failed: %s", child_id, type(exc).__name__)
        return READ_FAILED


def apply(famly: Famly, rows: list[dict], today: date) -> None:
    for row in rows:
        decision, child_id = row["decision"], row["childId"]
        stop = _unchanged(famly, row, today)
        if stop:
            row["results"].append(stop)
            logger.info("ADHOC DATES child=%s %s", child_id, stop)
            continue
        if decision.tag:
            code = famly.writer.tag(child_id, row["siteId"])
            row["results"].append(TAGGED if code in (writes.TAG_ADDED, writes.TAG_PRESENT) else TAG_FAILED)
        if decision.untag:
            code = famly.untag(child_id, [row["siteId"]])
            row["results"].append(UNTAGGED if code in (TAG_REMOVED, TAG_ABSENT) else UNTAG_FAILED)
        if decision.set_end or decision.clear_end:
            row["results"].append(famly.write_end(child_id, row["seen"], decision.set_end))
        if row["results"]:
            logger.info("ADHOC DATES child=%s %s", child_id, ",".join(row["results"]))


def _day(value: date) -> str:
    return value.strftime("%-d %b %Y")


def _planned(row: dict) -> list[str]:
    d = row["decision"]
    was = f" (was {_day(row['leave'])})" if row["leave"] else " (was blank)"
    out = ["add the Ad Hoc Only tag"] if d.tag else []
    if d.untag:
        out.append("remove the Ad Hoc Only tag (has a plan)")
    if d.set_end:
        out.append(f"set the leave date to {_day(d.set_end)}{was}")
    if d.clear_end:
        out.append(f"remove the leave date{was}")
    return out


def _done(row: dict) -> list[str]:
    d = row["decision"]
    was = f" (was {_day(row['leave'])})" if row["leave"] else ""
    words = {TAGGED: "Ad Hoc Only tag added", UNTAGGED: "Ad Hoc Only tag removed (has a plan)", END_CLEARED: f"leave date removed{was}",
             END_SET: f"leave date set to {_day(d.set_end)}{was}" if d.set_end else ""}
    return [words.get(code) or f":warning: {TEXT[code]}" for code in row["results"]]


def _esc(text: str) -> str:
    return " ".join(text.split()).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slack_text(rows: list[dict], new_issues: set) -> str | None:
    def line(row, parts):
        return f"• <{CHILD_URL.format(row['childId'])}|{_esc(row['name']) or 'Child'}> ({_esc(row['site'])}): {'; '.join(parts)}"
    done = [line(r, _done(r)) for r in rows if r["results"]]
    look = [line(r, [TEXT[i] for i in r["decision"].issues]) for r in rows
            if any(f"{r['childId']}:{i}" in new_issues for i in r["decision"].issues)]
    out = []
    if done:
        out += [":calendar: *Ad hoc children: leave dates and tags*", *done]
    if look:
        out += [":mag: *Ad hoc children to check by hand* (nothing was changed for these reasons)", *look]
    return "\n".join(out) or None


def _known() -> set:
    try:
        return set(json.loads(STATE_PATH.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return set()


def run(famly: Famly, *, confirm: bool = False, today: date | None = None, post=None,
        max_changes: int = MAX_CHANGES) -> dict:
    if confirm and not live():
        raise RuntimeError("ADHOC_LEAVE_DATES is not live")
    today = today or datetime.now(ZoneInfo("Europe/London")).date()
    try:
        rows = build(famly, today)
    except Exception as exc:  # noqa: BLE001 - a partial read must never lead to a write
        logger.error("ADHOC DATES stopped, a Famly list could not be read: %s", type(exc).__name__)
        if confirm and post:
            post(":warning: *Ad hoc leave dates*: Famly could not be read in full, so nothing was changed.")
        return {"live": confirm, "stopped": "read_failed", "changed": 0, "failed": 0, "lines": []}
    changing = [r for r in rows if r["decision"].changes]
    result = {"live": confirm, "toChange": len(changing), "toCheck": sum(bool(r["decision"].issues) for r in rows),
              "changed": 0, "failed": 0, "lines": []}
    result["lines"] = [f"{r['site']}: {r['name']}: " + "; ".join(_planned(r) + ["CHECK: " + TEXT[i] for i in r["decision"].issues])
                       for r in rows]
    if not confirm:                                   # the list also proves the second read the live run relies on
        result["secondReadDiffers"] = sum(_unchanged(famly, r, today) is not None for r in changing)
        return result
    if len(changing) > max_changes:
        logger.error("ADHOC DATES %s children to change, over the limit of %s: nothing written", len(changing), max_changes)
        if post:
            post(f":warning: *Ad hoc leave dates*: {len(changing)} children to change is over the limit of "
                 f"{max_changes}, so nothing was changed. Run adhoc-leave-dates by hand and check the list.")
        return {**result, "stopped": "too_many_changes"}
    apply(famly, changing, today)
    codes = [c for r in rows for c in r["results"]]
    result["changed"] = sum(c in (TAGGED, UNTAGGED, END_SET, END_CLEARED) for c in codes)
    result["failed"] = len(codes) - result["changed"]
    issues = {f"{r['childId']}:{i}" for r in rows for i in r["decision"].issues}
    text = slack_text(rows, issues - _known())
    result["postFailed"] = bool(post and text and not post(text))
    if not result["postFailed"]:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(sorted(issues)), encoding="utf-8")
    return result


def locked(fn):
    """Run fn() under the file lock; None when another run holds it."""
    with file_lock(LOCK_PATH) as held:
        return fn() if held else None
