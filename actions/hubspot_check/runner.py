"""hubspot-nightly-check: a nightly check of the HubSpot deal properties a Famly plan is priced from, on
open Operations deals. Read-only: reads go through the audit's ReadOnlyHubSpot (GET and the deal search only);
nothing is written to HubSpot or Famly. Files: the state file (var/, gitignored) and a CSV in reports/.

Scope: only deals WITH an entitlement (15 or 30 Hour Funding) AND a Funding Start Date. Any other deal is not
funded and is skipped (Drew, 2026-12-01: hours are set automatically from the entitlement; no entitlement or no
dates means the dates and amounts do not matter).

Funding that starts before the child's start date is fine (Drew, 2026-12-02): the Funding Start Date is when the
child COULD start being funded; the child's actual start date overrides it. Every check uses the EFFECTIVE funding
start, the later of the Funding Start Date and the child's start date. (The 2026-12-01 fix that moved the funding
start to the start date is gone; `hubspot-funding-start-revert` puts back what it moved.)

Checks (one issue per deal and code):
  * funding dates (Funding Start / End Date) that changed after the Famly plan was made (the latest time
    famly_plan_status became plan_created; read from the property history, current value vs value at that time);
  * date misalignment (effective funding start): funding end before funding start, funding start after the
    leave date;
  * the child's start date (actual_start_date_1) changed after the Famly plan was made (same history rule);
  * no hours, amount or rate checks: hours follow the entitlement, and some children split their funded hours
    with another nursery on purpose (Drew, 2026-12-01).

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
from datetime import date, datetime, timedelta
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

PLAN_CREATED = "plan_created"
FUNDING_DATES = ("funding_start_date", "funding_end_date")
ENTITLEMENT = "n15_or_30_hour_funding"
HISTORY_PROPERTIES = ("famly_plan_status", "funding_start_date", "funding_end_date", "actual_start_date_1",
                      ENTITLEMENT, "famly_funding_reconfirmation_status")
PROPERTIES = ("dealstage", "child_first_name", "child_last_name", "actual_start_date_1", "end_date",
              "funding_start_date", "funding_end_date",
              "n15_or_30_hour_funding", "famly_plan_status")

DATES_CHANGED = "funding_dates_changed_since_plan"
END_BEFORE_START = "funding_end_before_funding_start"
START_AFTER_LEAVE = "funding_start_after_leave"
START_CHANGED = "start_date_changed_since_plan"
UNREADABLE = "deal_value_unreadable"

# (heading, how to fix), in the order they are listed.
ISSUES = {
    DATES_CHANGED: (
        "Funding changed after the Famly plan was made",
        "Check the Funding Start / End Date and 15 or 30 Hour Funding on the deal are right (removed counts too). If "
        "they are, the child's Famly plans still use the old funding: ask an admin to update the plans."),
    END_BEFORE_START: (
        "Funding ends before it starts",
        "Correct the Funding Start Date or Funding End Date on the deal."),
    START_AFTER_LEAVE: (
        "Funding starts after the child's leave date",
        "Check the Funding Start Date and the leave date on the deal; clear the funding if the child leaves first."),
    START_CHANGED: (
        "Start date changed after the Famly plan was made",
        "Check the new start date on the deal is right. If it is, the child's Famly plans and start date still use "
        "the old date: ask an admin to update them."),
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


def effective_funding_start(f_start, start):
    """The later of the funding start and the child's start (either may be None): funding cannot begin before
    the child does."""
    if f_start and start:
        return max(f_start, start)
    return f_start


def _changed_since(history: dict, prop: str, plan_at) -> bool:
    """The property's value now differs from its value when the plan was made."""
    entries = history.get(prop, [])
    if not entries or entries[0][0] <= plan_at:
        return False
    return _same_date(entries[0][1], _value_at(entries, plan_at)) is False


def _funding_start_changed_since(history: dict, plan_at, start_now) -> bool:
    """The EFFECTIVE funding start (later of funding start and child's start) now differs from what it was when
    the plan was made. A move that stays on or before the child's start does not change it. A changed child's
    start date is reported on its own (START_CHANGED)."""
    if not _changed_since(history, "funding_start_date", plan_at):
        return False
    entries = history["funding_start_date"]
    start_entries = history.get("actual_start_date_1", [])
    start_then_raw = _value_at(start_entries, plan_at) if start_entries else ""
    try:
        f_now = derive.parse_hubspot_date(entries[0][1])
        f_then = derive.parse_hubspot_date(_value_at(entries, plan_at))
        start_then = derive.parse_hubspot_date(start_then_raw) if start_then_raw else start_now
    except ValueError:
        return True
    return effective_funding_start(f_now, start_now) != effective_funding_start(f_then, start_then)


def _text_changed_since(history: dict, prop: str, plan_at) -> bool:
    entries = history.get(prop, [])
    if not entries or entries[0][0] <= plan_at:
        return False
    return entries[0][1].strip().casefold() != _value_at(entries, plan_at).strip().casefold()


def history_codes(deal: dict, history: dict) -> list[str]:
    """Dates changed after the plan was made (the latest time famly_plan_status became plan_created)."""
    if str(deal.get("famly_plan_status") or "") != PLAN_CREATED:
        return []
    made = [s for s, v in history.get("famly_plan_status", []) if v == PLAN_CREATED]
    if not made:
        return []
    plan_at = max(made)
    try:
        start = derive.parse_hubspot_date(deal.get("actual_start_date_1"))
    except ValueError:
        start = None
    codes = []
    # An applied funding reconfirmation changed the Famly plans AND put the new funding end on the deal in one PATCH
    # (a minute allowed for its timestamps): only a change after that is news. `applied` without a funding end
    # written with it (the server did not copy the dates) excuses nothing.
    applied = [s for s, v in history.get("famly_funding_reconfirmation_status", []) if v == "applied"]
    copied = [s for s, _ in history.get("funding_end_date", []) if any(abs(s - a) <= timedelta(minutes=1) for a in applied)]
    end_at = max([plan_at] + copied)
    # every deal with a plan, funded today or not: funding removed after the plan still leaves a funded Famly plan
    if _funding_start_changed_since(history, plan_at, start) \
            or _changed_since(history, "funding_end_date", end_at) \
            or _text_changed_since(history, ENTITLEMENT, plan_at):
        codes.append(DATES_CHANGED)
    if _changed_since(history, "actual_start_date_1", plan_at):
        codes.append(START_CHANGED)
    return codes


def _same_date(a: str, b: str):
    try:
        return derive.parse_hubspot_date(a) == derive.parse_hubspot_date(b)
    except ValueError:
        return a == b


def is_funded(deal: dict) -> bool:
    """In scope: an entitlement (15 or 30 Hour Funding) AND a Funding Start Date. Anything else is not funded."""
    return bool(str(deal.get("n15_or_30_hour_funding") or "").strip()
                and str(deal.get("funding_start_date") or "").strip())


def value_codes(deal: dict) -> list[str]:
    """The checks on a funded deal's current values, on the effective funding start (funding that starts before
    the child is not an issue: the child's start overrides it)."""
    try:
        start = derive.parse_hubspot_date(deal.get("actual_start_date_1"))
        leave = derive.parse_hubspot_date(deal.get("end_date"))
        f_start = derive.parse_hubspot_date(deal.get("funding_start_date"))
        f_end = derive.parse_hubspot_date(deal.get("funding_end_date"))
    except ValueError:
        return [UNREADABLE]
    codes = []
    f_start = effective_funding_start(f_start, start)
    if f_start and f_end and f_end < f_start:
        codes.append(END_BEFORE_START)
    if f_start and leave and f_start > leave:
        codes.append(START_AFTER_LEAVE)
    return codes


def open_deals(hubspot) -> list[dict]:
    """Every Operations deal in an open stage: one stage-list read and the search pages."""
    stages = hubspot.stage_names()
    ids = [sid for sid, (pipeline, stage) in stages.items()
           if derive.norm_stage(pipeline) == OPERATIONS and derive.norm_stage(stage) not in CLOSED_STAGES]
    if not ids:
        return []
    return hubspot.search_deals([{"propertyName": "dealstage", "operator": "IN", "values": ids}], list(PROPERTIES))


def check(hubspot, deals: list[dict]) -> tuple[dict, dict, int]:
    """(issues {(code, deal_id): ""}, names {deal_id: name}, history read failures). The funding checks run only on funded deals (is_funded); the start date
    changed since the plan is checked on every deal with a plan."""
    issues, names, failed = {}, {}, 0
    for deal in deals:
        deal_id = str(deal["id"])
        codes = value_codes(deal) if is_funded(deal) else []
        detail = ""
        if str(deal.get("famly_plan_status") or "") == PLAN_CREATED:   # history only matters once a plan exists
            try:
                codes += history_codes(deal, read_history(hubspot, deal_id))
            except Exception as exc:  # noqa: BLE001 - one deal's history must not stop the night
                failed += 1
                logger.warning("hubspot-nightly-check: history read failed deal=%s (%s)", deal_id,
                               type(exc).__name__)
        for code in codes:
            issues[(code, deal_id)] = detail
        if codes:
            names[deal_id] = " ".join(str(deal.get(p) or "").strip()
                                      for p in ("child_first_name", "child_last_name")).strip()
    return issues, names, failed


def issues_text(issues: dict, new: set, names: dict) -> list[str]:
    from actions.onboard import notifier
    from integrations import slack

    if not issues:
        lines = ["✅ *HubSpot funding check: no open issues.*"]
        return ["\n".join(lines)]
    lines = [f"*HubSpot funding check: {len(issues)} open issue(s)*"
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
