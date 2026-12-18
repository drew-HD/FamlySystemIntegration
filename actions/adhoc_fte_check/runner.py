"""adhoc-fte-check: nightly, read-only. Ad hoc bookings can only ADD to FTE, so a room (or nursery) whose
monthly FTE is lower with ad hoc included than without is a data error. The known cause: an ad hoc booking on a
day the nursery is closed (e.g. a test child booked on 25 Dec). Famly then counts that day as open, and every
room's monthly average is divided over one more day.

For each nursery, this month and the next two: Famly's occupancy report (internal GraphQL, query only) by room
and month, with and without ad hoc. Any room or nursery total with FTE (with) < FTE (without) is an issue. For
each such month the report is read by day, both ways: a day with no FTE without ad hoc but FTE with it is a closed
day with a booking, and the children with FTE that day are named.

Slack: only when there is a NEW issue, then the full open list. Child names in Slack only; logs and the CSV in
reports/ carry child ids. State in var/ (gitignored). A Famly read failure stops the run (exit 1).
"""

import calendar
import csv
import json
import logging
import os
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)

QUERY = Path(__file__).with_name("occupancy.graphql")
OPERATION = "AdhocFteOccupancy"
# Each nursery uses one id as its institution, site and site set id (same as the Famly MCP's config).
SITES = {
    "HDCW": ("Canada Water", "f063972a-60bc-4d1e-a3cb-680c1c097122"),
    "HDWEST": ("Westminster", "91337453-8a6c-435e-ae84-f2a00575212a"),
    "HDCITY": ("City of London", "e91da3a4-1538-41ca-b23f-ca395916ace2"),
}
MONTHS = 3
NURSERY = "Whole nursery"
STATE_ENV = "ADHOC_FTE_CHECK_STATE_PATH"
DEFAULT_STATE = "var/adhoc_fte_check_state.json"
REPORTS_DIR = "reports"
KEEP_REPORTS = 14
MAX_MESSAGE_CHARS = 3500
NEW_MARK = " 🆕"
FIX = ("Cancel the ad hoc booking on the closed day in Famly (or move it to an open day). If no closed day is "
       "listed, compare the month with and without ad hoc in Famly's occupancy report.")


class CheckAborted(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def first_of_month(day: date) -> date:
    return day.replace(day=1)


def add_months(day: date, n: int) -> date:
    month = day.month - 1 + n
    return date(day.year + month // 12, month % 12 + 1, 1)


def occupancy(famly, site_id: str, start: date, periods: int, split: str, ad_hoc: bool,
              children: bool = False) -> dict:
    """One site's report: {"totals": [...], "groupings": [...]} (the site row). Raises on any read failure."""
    body = famly.execute(QUERY, {
        "siteSetId": site_id, "startDate": start.isoformat(), "periods": periods, "splitBy": split,
        "groupBy": "ROOM", "accountForChildAbsences": False, "includeAdHocBookings": ad_hoc,
        "includeChildren": children}, OPERATION)
    report = (((body or {}).get("data") or {}).get("attendance") or {}).get("occupancy") or {}
    report = report.get("bySiteSetV2")
    if not isinstance(report, dict):
        raise ValueError("occupancy report missing")
    sites = [s for s in report.get("sites") or [] if isinstance(s, dict)]
    if len(sites) != 1:
        raise ValueError("occupancy report: expected one site")
    return sites[0]


def _period(row: dict) -> str | None:
    return ((row or {}).get("period") or {}).get("from")


def fte_by_room(site_row: dict) -> dict:
    """{(room, period_from): fte or None}, with the nursery total under NURSERY. Rooms with no capacity
    (staff groups) are left out."""
    out = {}
    for t in site_row.get("totals") or []:
        if isinstance(t, dict) and _period(t):
            out[(NURSERY, _period(t))] = t.get("fteTotal")
    for g in site_row.get("groupings") or []:
        if not isinstance(g, dict):
            continue
        rows = [t for t in g.get("totals") or [] if isinstance(t, dict) and _period(t)]
        if not any(t.get("capacity") for t in rows):
            continue
        room = g.get("name") or "?"
        if any(k[0] == room for k in out):          # same name twice: keep both, told apart by id
            room = f"{room} ({g.get('groupingId') or '?'})"
        for t in rows:
            out[(room, _period(t))] = t.get("fteTotal")
    return out


def drops(with_ad_hoc: dict, without: dict) -> dict:
    """{(room, month): (without, with)} where including ad hoc lowers FTE."""
    found = {}
    for key, base in without.items():
        if not base:
            continue
        added = with_ad_hoc.get(key) or 0
        if round(added, 2) < round(base, 2):    # Famly's figures are rounded; ignore float noise
            found[key] = (base, added)
    return found


def closed_day_bookings(with_days: dict, without_days: dict) -> list[dict]:
    """Days with FTE only when ad hoc is included (nursery closed by plans), and the children on them.
    with_days must have been read with children."""
    base = fte_by_room(without_days)
    closed = sorted(d for (room, d), fte in fte_by_room(with_days).items()
                    if room == NURSERY and fte and not base.get((NURSERY, d)))
    out = []
    for day in closed:
        kids = []
        for g in with_days.get("groupings") or []:
            for c in (g or {}).get("children") or []:
                if any(_period(p) == day and (p or {}).get("fte") for p in (c or {}).get("data") or []):
                    kids.append({"childId": c.get("childId"), "name": c.get("name") or "",
                                 "room": g.get("name") or "?"})
        out.append({"date": day, "children": kids})
    return out


def check_site(famly, code: str, start: date) -> tuple[dict, dict]:
    """(issues {(code, room, month): (without, with)}, causes {(code, month): [closed days]})."""
    _, site_id = SITES[code]
    with_m = fte_by_room(occupancy(famly, site_id, start, MONTHS, "MONTH", True))
    without_m = fte_by_room(occupancy(famly, site_id, start, MONTHS, "MONTH", False))
    issues = {(code, room, month): v for (room, month), v in drops(with_m, without_m).items()}
    causes = {}
    for month in sorted({m for (_, _, m) in issues}):
        first = date.fromisoformat(month)
        days = calendar.monthrange(first.year, first.month)[1]
        with_d = occupancy(famly, site_id, first, days, "DAY", True, children=True)
        without_d = occupancy(famly, site_id, first, days, "DAY", False)
        causes[(code, month)] = closed_day_bookings(with_d, without_d)
    return issues, causes


def state_path() -> Path:
    return Path(os.environ.get(STATE_ENV) or DEFAULT_STATE)


def load_state(path: Path) -> set | None:
    try:
        return {tuple(i) for i in json.loads(path.read_text(encoding="utf-8"))["issues"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_state(path: Path, issues, today: date) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"runDate": today.isoformat(), "issues": sorted(list(i) for i in issues)},
                               indent=1), encoding="utf-8")


def _fmt(value) -> str:
    return f"{value:g}" if isinstance(value, (int, float)) else "0"


def _day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {d.strftime('%b')}"


def issues_text(issues: dict, causes: dict, new: set) -> list[str]:
    from integrations import slack

    lines = [f"*Ad hoc FTE check: {len(issues)} room-month(s) where including ad hoc LOWERS FTE*"
             + (f" ({len(new)} new{NEW_MARK})" if new else ""), f"_How to fix:_ {FIX}"]
    for (code, month) in sorted({(c, m) for (c, _, m) in issues}):
        label = SITES[code][0]
        heading = f"{label}, {date.fromisoformat(month).strftime('%B %Y')}"
        lines += ["", f"*{heading}*"]
        rooms = sorted((k for k in issues if k[0] == code and k[2] == month), key=lambda k: (k[1] != NURSERY, k[1]))
        for key in rooms:
            base, added = issues[key]
            lines.append(f"• {key[1]}: {_fmt(base)} FTE without ad hoc, {_fmt(added)} with"
                         + (NEW_MARK if key in new else ""))
        found = causes.get((code, month)) or []
        if not found:
            lines.append("_No ad hoc booking on a closed day found for this month._")
        for day in found:
            kids = ", ".join(f"{slack._slack_safe_name(k['name']) or 'Name not known'} ({k['room']})"
                             for k in day["children"]) or "no child listed"
            lines.append(f"Closed day with ad hoc: {_day(day['date'])}: {kids}")
    messages, current = [], ""
    for line in lines:
        if current and len(current) + len(line) + 1 > MAX_MESSAGE_CHARS:
            messages.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    return messages + [current]


def write_report(issues: dict, causes: dict, reports_dir: Path, today: date, tag: str) -> Path:
    """reports/adhoc_fte_check[_dryrun]_YYYY-MM-DD.csv: nursery, room, month, FTE both ways, closed days and
    child ids. No names."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    target = reports_dir / f"adhoc_fte_check{tag}_{today.isoformat()}.csv"
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["nursery", "room", "month", "fte_without_ad_hoc", "fte_with_ad_hoc", "closed_days",
                         "child_ids"])
        for (code, room, month), (base, added) in sorted(issues.items()):
            found = causes.get((code, month)) or []
            writer.writerow([code, room, month, base, added, " ".join(d["date"] for d in found),
                             " ".join(sorted({k["childId"] or "" for d in found for k in d["children"]}))])
    for old in sorted(reports_dir.glob(f"adhoc_fte_check{tag}_2*.csv"), reverse=True)[KEEP_REPORTS:]:
        old.unlink()
    return target


def _post(post, text: str) -> bool:
    try:
        return bool(post(text))
    except Exception as exc:  # noqa: BLE001
        logger.warning("adhoc-fte-check: Slack post failed (%s)", type(exc).__name__)
        return False


def run(famly, *, dry_run: bool = False, post=None, today: date | None = None,
        state_file: Path | None = None, reports_dir=None) -> dict:
    """The nightly check. `dry_run`: no Slack and no state; the messages are returned for the terminal."""
    if post is None and not dry_run:
        from integrations import slack
        post = slack.post_notice
    today = today or date.today()
    state_file = state_file or state_path()
    reports_dir = Path(reports_dir or REPORTS_DIR)
    start = first_of_month(today)
    issues, causes = {}, {}
    for code in SITES:
        try:
            site_issues, site_causes = check_site(famly, code, start)
        except Exception as exc:  # noqa: BLE001 - its type only
            reason = f"read_failed_{code}_{type(exc).__name__}"
            if not dry_run:
                _post(post, f"⚠️ Ad hoc FTE check stopped ({reason}); it runs again tomorrow.")
            logger.error("adhoc-fte-check: stopped code=%s", reason)
            raise CheckAborted(reason) from None
        issues.update(site_issues)
        causes.update(site_causes)
    tag = "_dryrun" if dry_run else ""
    target = write_report(issues, causes, reports_dir, today, tag)
    previous = load_state(state_file)
    new = set(issues) - (previous or set())
    child_ids = sorted({k["childId"] or "" for days in causes.values() for d in days for k in d["children"]})
    logger.info("adhoc-fte-check: open=%d new=%d closed_day_children=%s", len(issues), len(new),
                ",".join(child_ids) or "-")
    result = {"mode": "dry_run" if dry_run else "check", "from": start.isoformat(), "openIssues": len(issues),
              "new": len(new), "report": str(target)}
    messages = issues_text(issues, causes, new) if issues else []
    if dry_run:
        result["messages"] = messages
        return result
    posted = all([_post(post, text) for text in messages]) if new else True
    if posted:
        save_state(state_file, set(issues), today)
    result.update({"posted": bool(new) and posted, "postFailed": not posted})
    return result
