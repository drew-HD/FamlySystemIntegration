"""hubspot-nightly-check: a nightly check of the HubSpot deal properties a Famly plan is priced from, on
open Operations deals. Reads go through the audit's ReadOnlyHubSpot (GET and the deal search only); the one HubSpot
write is described below; nothing is written to Famly. Files: the state file (var/, gitignored) and a CSV in reports/.

Scope: only deals WITH an entitlement (15 or 30 Hour Funding) AND a Funding Start Date. Any other deal is not
funded and is skipped (Drew, 2026-12-01: hours are set automatically from the entitlement; no entitlement or no
dates means the dates and amounts do not matter).

The ONE write: funding that starts before the child's start date is moved to the start date in HubSpot
(`HubSpotDealWriter.write_funding_start`, one PATCH of funding_start_date only, never retried; live only, the dry
run lists what it would fix). Our own fix is not reported later as a funding date changed since the plan.

Checks (one issue per deal and code):
  * funding dates (Funding Start / End Date) that changed after the Famly plan was made (the latest time
    famly_plan_status became plan_created; read from the property history, current value vs value at that time);
  * date misalignment: funding start before the child's start date, funding end before funding start, funding
    start after the leave date;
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

PLAN_CREATED = "plan_created"
FUNDING_DATES = ("funding_start_date", "funding_end_date")
ENTITLEMENT = "n15_or_30_hour_funding"
HISTORY_PROPERTIES = ("famly_plan_status", "funding_start_date", "funding_end_date", "actual_start_date_1",
                      ENTITLEMENT)
PROPERTIES = ("dealstage", "child_first_name", "child_last_name", "actual_start_date_1", "end_date",
              "funding_start_date", "funding_end_date",
              "n15_or_30_hour_funding", "famly_plan_status")

DATES_CHANGED = "funding_dates_changed_since_plan"
END_BEFORE_START = "funding_end_before_funding_start"
START_AFTER_LEAVE = "funding_start_after_leave"
FIX_FAILED = "funding_start_fix_failed"
START_CHANGED = "start_date_changed_since_plan"
UNREADABLE = "deal_value_unreadable"

# (heading, how to fix), in the order they are listed.
ISSUES = {
    DATES_CHANGED: (
        "Funding changed after the Famly plan was made",
        "Check the Funding Start / End Date and 15 or 30 Hour Funding on the deal are right (removed counts too). If "
        "they are, the child's Famly plans still use the old funding: ask an admin to update the plans."),
    FIX_FAILED: (
        "Funding starts before the child's start date and could not be moved",
        "Set the Funding Start Date on the deal to the child's start date."),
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


def _changed_since(history: dict, prop: str, plan_at, start=None) -> bool:
    """The property's value now differs from its value when the plan was made. For funding_start_date, a move
    from an earlier date to the child's start date (`start`, our own fix) is not a change that matters."""
    entries = history.get(prop, [])
    if not entries or entries[0][0] <= plan_at:
        return False
    now, then = entries[0][1], _value_at(entries, plan_at)
    if _same_date(now, then) is not False:
        return False
    if prop == "funding_start_date" and start is not None:
        try:
            now_d, then_d = derive.parse_hubspot_date(now), derive.parse_hubspot_date(then)
        except ValueError:
            return True
        if now_d == start and then_d is not None and then_d < start:
            return False
    return True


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
    # every deal with a plan, funded today or not: funding removed after the plan still leaves a funded Famly plan
    if any(_changed_since(history, prop, plan_at, start) for prop in FUNDING_DATES) \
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


def value_codes(deal: dict) -> tuple[list[str], str | None]:
    """The checks on a funded deal's current values: (codes, the start date to move the funding start to, or
    None). Funding that starts before the child is not an issue: it is fixed (see run)."""
    try:
        start = derive.parse_hubspot_date(deal.get("actual_start_date_1"))
        leave = derive.parse_hubspot_date(deal.get("end_date"))
        f_start = derive.parse_hubspot_date(deal.get("funding_start_date"))
        f_end = derive.parse_hubspot_date(deal.get("funding_end_date"))
    except ValueError:
        return [UNREADABLE], None
    codes, fix_to = [], None
    if f_start and start and f_start < start:
        fix_to = start.isoformat()
        f_start = start                       # the checks below see the corrected date
    if f_start and f_end and f_end < f_start:
        codes.append(END_BEFORE_START)
    if f_start and leave and f_start > leave:
        codes.append(START_AFTER_LEAVE)
    return codes, fix_to


def open_deals(hubspot) -> list[dict]:
    """Every Operations deal in an open stage: one stage-list read and the search pages."""
    stages = hubspot.stage_names()
    ids = [sid for sid, (pipeline, stage) in stages.items()
           if derive.norm_stage(pipeline) == OPERATIONS and derive.norm_stage(stage) not in CLOSED_STAGES]
    if not ids:
        return []
    return hubspot.search_deals([{"propertyName": "dealstage", "operator": "IN", "values": ids}], list(PROPERTIES))


def check(hubspot, deals: list[dict]) -> tuple[dict, dict, int, dict]:
    """(issues {(code, deal_id): ""}, names {deal_id: name}, history read failures,
    fixes {deal_id: start date ISO}). The funding checks run only on funded deals (is_funded); the start date
    changed since the plan is checked on every deal with a plan."""
    issues, names, failed, fixes = {}, {}, 0, {}
    for deal in deals:
        deal_id = str(deal["id"])
        codes, fix_to = value_codes(deal) if is_funded(deal) else ([], None)
        detail = ""
        if fix_to:
            fixes[deal_id] = fix_to
        if str(deal.get("famly_plan_status") or "") == PLAN_CREATED:   # history only matters once a plan exists
            try:
                codes += history_codes(deal, read_history(hubspot, deal_id))
            except Exception as exc:  # noqa: BLE001 - one deal's history must not stop the night
                failed += 1
                logger.warning("hubspot-nightly-check: history read failed deal=%s (%s)", deal_id,
                               type(exc).__name__)
        for code in codes:
            issues[(code, deal_id)] = detail
        if codes or fix_to:
            names[deal_id] = " ".join(str(deal.get(p) or "").strip()
                                      for p in ("child_first_name", "child_last_name")).strip()
    return issues, names, failed, fixes


def apply_fixes(writer, fixes: dict, dry_run: bool) -> tuple[list, list]:
    """Move each early funding start to the child's start date: (fixed deal ids, failed deal ids). Dry run:
    nothing is written and every fix is listed as fixed (\"would fix\"). One PATCH per deal, never retried."""
    if dry_run:
        return sorted(fixes), []
    fixed, failed = [], []
    for deal_id, start in sorted(fixes.items()):
        try:
            writer.write_funding_start(deal_id, start)
            fixed.append(deal_id)
        except Exception as exc:  # noqa: BLE001 - one deal must not stop the night
            failed.append(deal_id)
            logger.warning("hubspot-nightly-check: funding start fix failed deal=%s (%s)", deal_id,
                           type(exc).__name__)
    logger.info("hubspot-nightly-check: funding start fixed=%d failed=%d", len(fixed), len(failed))
    return fixed, failed


def fixed_text(fixed: list, names: dict, dry_run: bool) -> list[str]:
    from actions.onboard import notifier
    from integrations import slack

    if not fixed:
        return []
    heading = "Would move" if dry_run else "Moved"
    lines = ["", f"*{heading} the funding start to the child's start date* ({len(fixed)})"]
    bullets = sorted((slack._slack_safe_name(names.get(d, "")) or "Name not known", d) for d in fixed)
    lines += [f"• {name}: deal {notifier.deal_ref(d)}" for name, d in sorted(bullets, key=lambda b: b[0].casefold())]
    return lines


def issues_text(issues: dict, new: set, names: dict, extra: list | None = None) -> list[str]:
    from actions.onboard import notifier
    from integrations import slack

    if not issues:
        lines = ["✅ *HubSpot funding check: no open issues.*"] + list(extra or [])
        return ["\n".join(lines)]
    lines = [f"*HubSpot funding check: {len(issues)} open issue(s)*"
             + (f" ({len(new)} new{NEW_MARK})" if new else "")] + list(extra or [])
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
        state_file: Path | None = None, reports_dir=None, writer=None) -> dict:
    """The nightly check. `dry_run`: no Slack, no state and no HubSpot write; the messages are returned for the
    terminal. `writer` (live only): has `write_funding_start(deal_id, iso)` (core.hubspot.HubSpotDealWriter)."""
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
    issues, names, failed, fixes = check(hubspot, deals)
    if fixes and not dry_run and writer is None:
        from core.hubspot import HubSpotDealWriter
        writer = HubSpotDealWriter()
    fixed, fix_failed = apply_fixes(writer, fixes, dry_run)
    for deal_id in fix_failed:
        issues[(FIX_FAILED, deal_id)] = ""
    tag = "_dryrun" if dry_run else ""
    target = write_report(issues, reports_dir, today, tag)
    previous = load_state(state_file)
    new = set(issues) - previous if previous is not None else set()
    messages = issues_text(issues, new, names, fixed_text(fixed, names, dry_run))
    counts: dict = {}
    for code, _ in issues:
        counts[code] = counts.get(code, 0) + 1
    result = {"mode": "dry_run" if dry_run else "check", "deals": len(deals), "openIssues": len(issues),
              "new": len(new), "historyReadFailed": failed, "fundingStartFixed": len(fixed),
              "fundingStartFixFailed": len(fix_failed), "codes": dict(sorted(counts.items())),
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
