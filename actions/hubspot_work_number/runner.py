"""hubspot-work-number-migrate: ONE-OFF (Drew 2026-12-03). Copy every contact's old text property
`work_contact_number` into the new phone-number property `work_number`, so the old one can be deleted by hand.

    * reads every contact with `work_contact_number` set (contact search, read-only);
    * `work_number` empty: copy, as +44 E.164, only numbers that normalise confidently. The rest are NOT sent
      (`skipped_unnormalised`, ids only, for a person to fix in HubSpot): a batch update is all or nothing, and the
      2026-12-03 run failed every batch while they were in it;
    * `work_number` already the same number: nothing to do;
    * `work_number` set to a DIFFERENT number: left alone and listed (`conflict`) for a person to check.
Writes are batches of up to 100 (`HubSpotDealWriter.write_work_numbers`), each sent once, never retried. Dry run
(default) writes nothing. CSV in reports/ with contact ids and outcomes only; numbers are never printed or logged.
Never touches `work_contact_number` itself, any other property, or Famly.
"""

import csv
import logging
from datetime import datetime
from pathlib import Path

from actions.onboard.phone import normalise_uk
from core.hubspot import OLD_WORK_NUMBER_PROPERTY, WORK_NUMBER_PROPERTY

logger = logging.getLogger(__name__)

REPORTS_DIR = Path("reports")
BATCH = 100
WOULD_COPY, COPIED, FAILED, SAME, CONFLICT = "would_copy", "copied", "failed", "already_same", "conflict"
SKIPPED_UNNORMALISED = "skipped_unnormalised"


def _value(raw: str) -> tuple[str, bool]:
    """(the value to write, normalised?)"""
    text = str(raw or "").strip()
    number = normalise_uk(text)
    return (number, True) if number else (text, False)


def plan(contacts: list) -> tuple[list, dict]:
    """([contact id, status]), {contact id: value to write}. Memory only."""
    rows, values = [], {}
    for contact in contacts:
        cid = str(contact["id"])
        old = str(contact.get(OLD_WORK_NUMBER_PROPERTY) or "").strip()
        new = str(contact.get(WORK_NUMBER_PROPERTY) or "").strip()
        if not old:
            continue
        value, clean = _value(old)
        if new:
            rows.append([cid, SAME if _value(new)[0] == value else CONFLICT])
            continue
        if not clean:
            rows.append([cid, SKIPPED_UNNORMALISED])
            continue
        values[cid] = value
        rows.append([cid, WOULD_COPY])
    return rows, values


def run(hubspot, *, confirm: bool = False, writer=None, reports_dir=None) -> dict:
    contacts = hubspot.search_contacts([{"propertyName": OLD_WORK_NUMBER_PROPERTY, "operator": "HAS_PROPERTY"}],
                                       ["hs_object_id", OLD_WORK_NUMBER_PROPERTY, WORK_NUMBER_PROPERTY])
    rows, values = plan(contacts)
    if confirm and values:
        writer = writer or hubspot
        status = {r[0]: r for r in rows}
        ids = list(values)
        for start in range(0, len(ids), BATCH):
            chunk = {cid: values[cid] for cid in ids[start:start + BATCH]}
            try:
                updated = writer.write_work_numbers(chunk)           # one batch, never retried
            except Exception as exc:  # noqa: BLE001 - one batch must not stop the run
                logger.warning("work-number-migrate: batch at %d failed (%s, HTTP %s)", start, type(exc).__name__,
                               getattr(exc, "status_code", None))
                updated = set()
            for cid in chunk:
                row = status[cid]
                row[1] = COPIED if cid in updated else FAILED
    target_dir = Path(reports_dir or REPORTS_DIR)
    target_dir.mkdir(parents=True, exist_ok=True)
    tag = "" if confirm else "_dryrun"
    report = target_dir / f"work_number_migrate{tag}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    with report.open("w", newline="", encoding="utf-8") as handle:
        out = csv.writer(handle)
        out.writerow(["contact_id", "status"])
        out.writerows(sorted(rows, key=lambda r: (r[1], r[0])))
    counts: dict = {}
    for row in rows:
        counts[row[1]] = counts.get(row[1], 0) + 1
    mode = "live" if confirm else "dry_run"
    logger.info("work-number-migrate: mode=%s contacts=%d %s", mode, len(contacts), dict(sorted(counts.items())))
    return {"mode": mode, "contacts": len(contacts), "counts": dict(sorted(counts.items())), "report": str(report),
            "next": "check the CSV; delete work_contact_number in HubSpot by hand once every row is copied"
                    " or resolved" if confirm else "run again with --confirm to copy"}
