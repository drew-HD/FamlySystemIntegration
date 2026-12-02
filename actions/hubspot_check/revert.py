"""hubspot-funding-start-revert: ONE-OFF. Put back the Funding Start Dates that the 2026-12-02 03:00 nightly check
moved to the child's start date (that fix was wrong: funding may start before the child; the child's start date
overrides it, Drew 2026-12-02).

For every open Operations deal, read the funding_start_date history (one GET). A deal is restored when:
  * a change was made inside WINDOW (the nightly run) and its new value is the child's start date;
  * the deal's CURRENT value is still that date (anyone who changed it since is left alone: "changed_since");
  * the value just before that change is a date earlier than it ("no_earlier_value" otherwise).
Then ONE PATCH of funding_start_date back to that earlier value (`HubSpotDealWriter.write_funding_start`), never
retried. Dry run (default) writes nothing and lists what it would do. CSV in reports/ (deal ids and dates, no
names). Nothing is written to Famly.
"""

import csv
import logging
from datetime import date, datetime, timezone
from pathlib import Path

from actions.onboard_dry_run import derive

from . import runner

logger = logging.getLogger(__name__)

WINDOW = (datetime(2026, 12, 2, 2, 55, tzinfo=timezone.utc), datetime(2026, 12, 2, 3, 15, tzinfo=timezone.utc))

WOULD_RESTORE = "would_restore"
RESTORED = "restored"
FAILED = "failed"
CHANGED_SINCE = "changed_since"
NO_EARLIER = "no_earlier_value"
HISTORY_FAILED = "history_read_failed"


def _date(value):
    try:
        return derive.parse_hubspot_date(value)
    except ValueError:
        return None


def plan_for(deal: dict, history: dict) -> tuple[str, str, str] | None:
    """(status, current ISO, restore ISO) for a deal our fix moved, or None when the fix did not touch it."""
    entries = history.get("funding_start_date", [])          # newest first
    start_entries = history.get("actual_start_date_1", [])
    start_now = _date(deal.get("actual_start_date_1"))

    def start_at(stamp):                                     # the child's start date when the nightly run wrote
        raw = runner._value_at(start_entries, stamp) if start_entries else ""
        return _date(raw) if raw else start_now

    ours = next((i for i, (stamp, value) in enumerate(entries)
                 if WINDOW[0] <= stamp <= WINDOW[1] and start_at(stamp) is not None
                 and _date(value) == start_at(stamp)), None)
    if ours is None:
        return None
    moved_to = _date(entries[ours][1])
    current = _date(entries[0][1]) if entries else None
    earlier = _date(entries[ours + 1][1]) if ours + 1 < len(entries) else None
    current_iso = current.isoformat() if current else str(entries[0][1] if entries else "")
    if current != moved_to:
        return CHANGED_SINCE, current_iso, ""
    if earlier is None or earlier >= moved_to:
        return NO_EARLIER, current_iso, ""
    return WOULD_RESTORE, current_iso, earlier.isoformat()


def run(hubspot, *, confirm: bool = False, writer=None, reports_dir=None, today: date | None = None) -> dict:
    deals = runner.open_deals(hubspot)
    rows = []
    for deal in deals:
        deal_id = str(deal["id"])
        try:
            history = runner.read_history(hubspot, deal_id)
        except Exception as exc:  # noqa: BLE001 - one deal must not stop the run
            logger.warning("funding-start-revert: history read failed deal=%s (%s)", deal_id, type(exc).__name__)
            rows.append([deal_id, HISTORY_FAILED, "", ""])
            continue
        found = plan_for(deal, history)
        if found:
            rows.append([deal_id, *found])
    if confirm and any(r[1] == WOULD_RESTORE for r in rows):
        if writer is None:
            from core.hubspot import HubSpotDealWriter
            writer = HubSpotDealWriter()
        for row in rows:
            if row[1] != WOULD_RESTORE:
                continue
            try:
                writer.write_funding_start(row[0], row[3])          # one PATCH, never retried
                row[1] = RESTORED
            except Exception as exc:  # noqa: BLE001 - one deal must not stop the run
                row[1] = FAILED
                logger.warning("funding-start-revert: write failed deal=%s (%s)", row[0], type(exc).__name__)
    reports_dir = Path(reports_dir or runner.REPORTS_DIR)
    reports_dir.mkdir(parents=True, exist_ok=True)
    tag = "" if confirm else "_dryrun"
    stamp = (today or date.today()).isoformat()
    target = reports_dir / f"funding_start_revert{tag}_{stamp}.csv"
    with target.open("w", newline="", encoding="utf-8") as handle:
        out = csv.writer(handle)
        out.writerow(["deal_id", "status", "current_funding_start", "restore_to"])
        out.writerows(sorted(rows, key=lambda r: (r[1], r[0])))
    counts: dict = {}
    for row in rows:
        counts[row[1]] = counts.get(row[1], 0) + 1
    logger.info("funding-start-revert: mode=%s deals=%d %s", "live" if confirm else "dry_run", len(deals),
                dict(sorted(counts.items())))
    return {"mode": "live" if confirm else "dry_run", "deals": len(deals), "counts": dict(sorted(counts.items())),
            "report": str(target)}
