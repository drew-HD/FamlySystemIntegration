"""hubspot-nightly-check: a READ-ONLY nightly check of the HubSpot deal properties a Famly plan is priced from, on
open Operations deals. Nothing is written to HubSpot or Famly (the HubSpot client is the audit's ReadOnlyHubSpot:
GET and the deal search only); the only writes are the state file (var/, gitignored) and a CSV in reports/.

Checks (one issue per deal and code):
  * funding dates (Funding Start / End Date) that changed after the Famly plan was made (the latest time
    famly_plan_status became plan_created; read from the property history, current value vs value at that time);
  * date misalignment: funding start before the child's start date, funding end before funding start, funding
    start after the leave date;
  * fee inputs that cannot be right: funding amount with no funding dates or no funded hours, funded hours above
    the entitlement (15 h = 47.5 a month, 30 h = 95), a funding amount per funded hour outside RATE_MIN..RATE_MAX,
    and a funding amount last calculated before Funded Hours per Month was changed (stale).

Slack (modelled on registry-refresh): the FULL list of open issues every night, one heading per issue with what is
wrong and how to fix it, one bullet per deal (child name and deal link), new ones marked. Child names go to Slack
only (in memory), never the log, the CSV or the state file. Closed stages (Left Nursery, Closed Lost, Ad Hoc
Completed) are left out. A failed search stops the run (one Slack line); a failed history read for one deal skips
that deal's history checks and is counted.
"""

import csv
import json
import logging
import os
from datetime import date, datetime
from pathlib import Path

from actions.onboard_dry_run import derive

logger = logging.getLogger(__name__)

OPERATIONS = "operations"
CLOSED_STAGES = {"left nursery", "closed lost", "ad hoc completed"}
STATE_ENV = "HUBSPOT_CHECK_STATE_PATH"
DEFAULT_STATE = "var/hubspot_check_state.json"
REPORTS_DIR = "reports"
KEEP_REPORTS = 14
MAX_MESSAGE_CHARS = 3500
NEW_MARK = " 🆕"
RECHECK = "Fixed ones drop off this list after the next nightly check."

# Funded hours a month per entitlement (term time: hours x 38 weeks / 12), and the plausible funding amount per
# funded hour (operations deals sit at about £11-£16; see the plan doc).
ENTITLEMENT_HOURS = {"15 hours": 47.5, "30 hours": 95.0}
HOURS_TOLERANCE = 0.5
RATE_MIN, RATE_MAX = 8.0, 20.0

PLAN_CREATED = "plan_created"
FUNDING_DATES = ("funding_start_date", "funding_end_date")
HISTORY_PROPERTIES = ("famly_plan_status", "funding_start_date", "funding_end_date", "funding_amount",
                      "funded_hours_per_month")
PROPERTIES = ("dealstage", "child_first_name", "child_last_name", "actual_start_date_1", "end_date",
              "funding_start_date", "funding_end_date", "funding_amount", "funded_hours_per_month",
              "n15_or_30_hour_funding", "famly_plan_status")

DATES_CHANGED = "funding_dates_changed_since_plan"
START_BEFORE = "funding_start_before_start"
END_BEFORE_START = "funding_end_before_funding_start"
START_AFTER_LEAVE = "funding_start_after_leave"
DATES_MISSING = "funding_dates_missing"
NO_HOURS = "funding_without_hours"
OVER_ENTITLEMENT = "funded_hours_over_entitlement"
RATE = "funding_rate_implausible"
STALE = "funding_amount_stale"
UNREADABLE = "deal_value_unreadable"

# (heading, how to fix), in the order they are listed.
ISSUES = {
    DATES_CHANGED: (
        "Funding dates changed after the Famly plan was made",
        "Check the new Funding Start / End Date on the deal are right. If they are, the child's Famly plans still "
        "use the old dates: ask an admin to update the plans from the new date."),
    START_BEFORE: (
        "Funding starts before the child's start date",
        "Correct the Funding Start Date (or the start date) on the deal. Funding cannot start before the child."),
    END_BEFORE_START: (
        "Funding ends before it starts",
        "Correct the Funding Start Date or Funding End Date on the deal."),
    START_AFTER_LEAVE: (
        "Funding starts after the child's leave date",
        "Check the Funding Start Date and the leave date on the deal; clear the funding if the child leaves first."),
    DATES_MISSING: (
        "Funding amount set but no funding dates",
        "Add the Funding Start Date and Funding End Date on the deal, or clear the funding if the child is not "
        "funded."),
    NO_HOURS: (
        "Funding amount set but no funded hours",
        "Set Funded Hours per Month on the deal (47.5 for 15 hours, 95 for 30 hours) so the funding amount is "
        "recalculated, or clear the funding amount."),
    OVER_ENTITLEMENT: (
        "Funded hours are more than the funding entitlement",
        "Check Funded Hours per Month against 15 or 30 Hour Funding (at most 47.5 or 95 a month)."),
    RATE: (
        "Funding amount does not fit the funded hours",
        "Check Funded Hours per Month, then let the 'Ops & Sales - Estimated Funding Income' workflow recalculate "
        "the Funding Amount (re-enrol the deal). Ask an admin if it still looks wrong."),
    STALE: (
        "Funding amount was calculated before the funded hours last changed",
        "Re-enrol the deal in the 'Ops & Sales - Estimated Funding Income' workflow so the Funding Amount is "
        "recalculated from the current hours."),
    UNREADABLE: (
        "A date or number on the deal cannot be read",
        "Open the deal and correct the funding, start or leave dates and the funding figures."),
}


class CheckAborted(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def state_path() -> Path:
    return Path(os.environ.get(STATE_ENV) or DEFAULT_STATE)


def load_state(path: Path) -> set | None:
    try:
        return {tuple(i) for i in json.loads(path.read_text(encoding="utf-8"))["issues"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_state(path: Path, issues: set, today: date) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"runDate": today.isoformat(), "issues": sorted(list(i) for i in issues)},
                               indent=1), encoding="utf-8")


def _number(value) -> float | None:
    """A HubSpot number, None when empty. Raises ValueError for text that is not a number."""
    if value is None or str(value).strip() == "":
        return None
    return float(str(value).strip())


def _ts(value) -> datetime:
    text = str(value)
    if text.isdigit():
        return datetime.fromtimestamp(int(text) / 1000).astimezone()
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def read_history(hubspot, deal_id: str) -> dict:
    """{property: [(timestamp, value), ...] newest first}. One GET (read-only)."""
    body = hubspot._get(f"/crm/v3/objects/deals/{deal_id}",
                        {"propertiesWithHistory": ",".join(HISTORY_PROPERTIES)})
    out = {}
    for prop, entries in (body.get("propertiesWithHistory") or {}).items():
        rows = [(_ts(e["timestamp"]), str(e.get("value") or "")) for e in entries or [] if e.get("timestamp")]
        out[prop] = sorted(rows, key=lambda r: r[0], reverse=True)
    return out


def _value_at(entries, when):
    for stamp, value in entries:            # newest first
        if stamp <= when:
            return value
    return ""


def history_codes(deal: dict, history: dict) -> list[str]:
    codes = []
    if str(deal.get("famly_plan_status") or "") == PLAN_CREATED:
        made = [s for s, v in history.get("famly_plan_status", []) if v == PLAN_CREATED]
        if made:
            plan_at = max(made)
            for prop in FUNDING_DATES:
                entries = history.get(prop, [])
                if not entries or entries[0][0] <= plan_at:
                    continue
                if _same_date(entries[0][1], _value_at(entries, plan_at)) is False:
                    codes.append(DATES_CHANGED)
                    break
    amount, hours = history.get("funding_amount", []), history.get("funded_hours_per_month", [])
    if amount and hours and amount[0][1] and hours[0][0] > amount[0][0]:
        codes.append(STALE)
    return codes


def _same_date(a: str, b: str):
    try:
        return derive.parse_hubspot_date(a) == derive.parse_hubspot_date(b)
    except ValueError:
        return a == b


def value_codes(deal: dict) -> tuple[list[str], str]:
    """The checks on the deal's current values: (codes, detail for the Slack bullet; figures only)."""
    try:
        start = derive.parse_hubspot_date(deal.get("actual_start_date_1"))
        leave = derive.parse_hubspot_date(deal.get("end_date"))
        f_start = derive.parse_hubspot_date(deal.get("funding_start_date"))
        f_end = derive.parse_hubspot_date(deal.get("funding_end_date"))
        amount = _number(deal.get("funding_amount"))
        hours = _number(deal.get("funded_hours_per_month"))
    except ValueError:
        return [UNREADABLE], ""
    codes, detail = [], ""
    if f_start and start and f_start < start:
        codes.append(START_BEFORE)
    if f_start and f_end and f_end < f_start:
        codes.append(END_BEFORE_START)
    if f_start and leave and f_start > leave:
        codes.append(START_AFTER_LEAVE)
    funded = bool(amount and amount > 0)
    if funded and not f_start:
        codes.append(DATES_MISSING)
    if funded and not hours:
        codes.append(NO_HOURS)
    cap = ENTITLEMENT_HOURS.get(" ".join(str(deal.get("n15_or_30_hour_funding") or "").lower().split()))
    if hours and cap is not None and hours > cap + HOURS_TOLERANCE:
        codes.append(OVER_ENTITLEMENT)
    if funded and hours and hours > 0:
        rate = amount / hours
        if not RATE_MIN <= rate <= RATE_MAX:
            codes.append(RATE)
            detail = f"£{amount:,.2f} for {hours:g} funded hours a month (£{rate:,.2f} an hour)"
    return codes, detail


def _has_funding(deal: dict) -> bool:
    return any(str(deal.get(p) or "").strip() for p in ("funding_amount", "funding_start_date",
                                                         "funding_end_date", "funded_hours_per_month"))


def open_deals(hubspot) -> list[dict]:
    """Every Operations deal in an open stage: one stage-list read and the search pages."""
    stages = hubspot.stage_names()
    ids = [sid for sid, (pipeline, stage) in stages.items()
           if derive.norm_stage(pipeline) == OPERATIONS and derive.norm_stage(stage) not in CLOSED_STAGES]
    if not ids:
        return []
    return hubspot.search_deals([{"propertyName": "dealstage", "operator": "IN", "values": ids}], list(PROPERTIES))


def check(hubspot, deals: list[dict]) -> tuple[dict, dict, int]:
    """(issues {(code, deal_id): detail}, names {deal_id: name}, history read failures)."""
    issues, names, failed = {}, {}, 0
    for deal in deals:
        deal_id = str(deal["id"])
        codes, detail = value_codes(deal)
        if _has_funding(deal):
            try:
                codes += history_codes(deal, read_history(hubspot, deal_id))
            except Exception as exc:  # noqa: BLE001 - one deal's history must not stop the night
                failed += 1
                logger.warning("hubspot-nightly-check: history read failed deal=%s (%s)", deal_id,
                               type(exc).__name__)
        for code in codes:
            issues[(code, deal_id)] = detail if code == RATE else ""
        if codes:
            names[deal_id] = " ".join(str(deal.get(p) or "").strip()
                                      for p in ("child_first_name", "child_last_name")).strip()
    return issues, names, failed


def issues_text(issues: dict, new: set, names: dict) -> list[str]:
    from actions.onboard import notifier
    from integrations import slack

    if not issues:
        return ["✅ *HubSpot funding and fee check: no open issues.*"]
    lines = [f"*HubSpot funding and fee check: {len(issues)} open issue(s)*"
             + (f" ({len(new)} new{NEW_MARK})" if new else "")]
    by_code: dict = {}
    for key in issues:
        by_code.setdefault(key[0], []).append(key)
    for code in [c for c in ISSUES if c in by_code]:
        heading, fix = ISSUES[code]
        lines += ["", f"*{heading}* ({len(by_code[code])})", f"_How to fix:_ {fix}"]
        bullets = []
        for key in by_code[code]:
            deal_id = key[1]
            name = slack._slack_safe_name(names.get(deal_id, "")) or "Name not known"
            detail = f" ({issues[key]})" if issues[key] else ""
            bullets.append((name.casefold(), f"• {name}: deal {notifier.deal_ref(deal_id)}{detail}"
                            + (NEW_MARK if key in new else "")))
        lines += [text for _, text in sorted(bullets)]
    lines += ["", RECHECK]
    messages, current = [], ""
    for line in lines:
        if current and len(current) + len(line) + 1 > MAX_MESSAGE_CHARS:
            messages.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    return messages + [current]


def write_report(issues: dict, reports_dir: Path, today: date, tag: str) -> Path:
    """reports/hubspot_check[_dryrun]_YYYY-MM-DD.csv: code, deal id, issue, figures. No names."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    target = reports_dir / f"hubspot_check{tag}_{today.isoformat()}.csv"
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["code", "deal_id", "issue", "detail"])
        for (code, deal_id), detail in sorted(issues.items()):
            writer.writerow([code, deal_id, ISSUES[code][0], detail])
    for old in sorted(reports_dir.glob(f"hubspot_check{tag}_2*.csv"), reverse=True)[KEEP_REPORTS:]:
        old.unlink()
    return target


def _post(post, text: str) -> bool:
    try:
        return bool(post(text))
    except Exception as exc:  # noqa: BLE001
        logger.warning("hubspot-nightly-check: Slack post failed (%s)", type(exc).__name__)
        return False


def run(hubspot, *, dry_run: bool = False, post=None, today: date | None = None,
        state_file: Path | None = None, reports_dir=None) -> dict:
    """The nightly check. `dry_run`: no Slack and no state; the messages are returned for the terminal."""
    if post is None and not dry_run:
        from actions.onboard import notifier
        post = notifier.SlackNotifier().notice
    today = today or date.today()
    state_file = state_file or state_path()
    reports_dir = Path(reports_dir or REPORTS_DIR)
    try:
        deals = open_deals(hubspot)
    except Exception as exc:  # noqa: BLE001 - its type only
        code = f"read_failed_{type(exc).__name__}"
        if not dry_run:
            _post(post, f"⚠️ HubSpot funding and fee check stopped ({code}); it runs again tomorrow. Ask an admin "
                        "if this repeats.")
        logger.error("hubspot-nightly-check: stopped code=%s", code)
        raise CheckAborted(code) from None
    issues, names, failed = check(hubspot, deals)
    tag = "_dryrun" if dry_run else ""
    target = write_report(issues, reports_dir, today, tag)
    previous = load_state(state_file)
    new = set(issues) - previous if previous is not None else set()
    messages = issues_text(issues, new, names)
    counts: dict = {}
    for code, _ in issues:
        counts[code] = counts.get(code, 0) + 1
    result = {"mode": "dry_run" if dry_run else "check", "deals": len(deals), "openIssues": len(issues),
              "new": len(new), "historyReadFailed": failed, "codes": dict(sorted(counts.items())),
              "report": str(target)}
    if dry_run:
        result["messages"] = messages
        return result
    posted = all([_post(post, text) for text in messages])
    if posted:
        save_state(state_file, set(issues), today)
    logger.info("hubspot-nightly-check: deals=%d open=%d new=%d history_failed=%d posted=%s", len(deals),
                len(issues), len(new), failed, posted)
    result.update({"posted": posted, "postFailed": not posted})
    return result
