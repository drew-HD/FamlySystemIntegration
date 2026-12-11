"""hubspot-email-restore: ONE-OFF (Drew 2026-12-11). HubSpot's own Xero app (its contact sync is now off) blanked
`email` on HubSpot contacts on 2026-12-10, copying the email-less Xero contacts our sync makes. HubSpot's property
history still holds the old values; this puts them back.

    * candidates: contacts with no email, modified on/after 2026-12-10 (contact search, read-only);
    * history read in batches of 50 (read-only; HubSpot's limit). A contact is restored only when its newest email change is a
      blank, made by an INTEGRATION labelled Xero (or unlabelled with a --source-id given) on/after 2026-12-10, and
      a non-blank value from before 2026-12-10 exists: that value is written back (history sorted by time here). Everything else is listed, never written;
    * a contact whose email is set again is left alone (`has_email`), checked again just before each write;
    * one PATCH of `email` per contact (`HubSpotDealWriter.write_restored_email`), never retried; 409 (another
      contact holds that email) = `conflict`, for a person to check.
Dry run (default) writes nothing. CSV in reports/ with contact ids, outcomes and the history source only; emails
are never printed, logged or written to the CSV. Touches no other property and never Famly.
"""

import csv
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

REPORTS_DIR = Path("reports")
BATCH = 50                                 # HubSpot's limit for property-history batch reads
INCIDENT_FROM = datetime(2026, 12, 10, tzinfo=timezone.utc)
WRITE_PAUSE_SECONDS = 0.15                 # stay well under HubSpot's 10-second request limit

WOULD_RESTORE, RESTORED, FAILED, CONFLICT = "would_restore", "restored", "failed", "conflict"
HAS_EMAIL, NO_HISTORY, NOT_XERO, NO_PRIOR, BEFORE = ("has_email", "no_history", "not_xero", "no_prior_value",
                                                     "blanked_before_incident")
UNREADABLE, CHANGED_DURING, NOT_REREAD = "unreadable_history", "changed_during_incident", "not_reread"


def _when(entry: dict) -> datetime | None:
    raw = entry.get("timestamp")
    try:
        if isinstance(raw, (int, float)) or str(raw).isdigit():
            return datetime.fromtimestamp(int(raw) / 1000, tz=timezone.utc)
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None


def _source(entry: dict) -> str:
    return ":".join(str(entry.get(k) or "") for k in ("sourceType", "sourceId", "sourceLabel"))


def decide(current: str, history: list, source_ids=()) -> tuple[str, str, str]:
    """(status, value to write or "", source of the blanking change). Memory only. History is sorted newest first
    here (never trusting the API's order); an entry with no readable time makes the contact unrestorable. The value
    restored must date from BEFORE the incident, so nothing written during it (e.g. by the Xero app) comes back."""
    if str(current or "").strip():
        return HAS_EMAIL, "", ""
    if not history:
        return NO_HISTORY, "", ""
    timed = [(_when(e), e) for e in history]
    if any(when is None for when, _ in timed):
        return UNREADABLE, "", ""
    timed.sort(key=lambda pair: pair[0], reverse=True)
    when, newest = timed[0]
    source = _source(newest)
    if str(newest.get("value") or "").strip():
        return NO_PRIOR, "", source                      # history disagrees with the blank: leave it
    if when < INCIDENT_FROM:
        return BEFORE, "", source
    label = str(newest.get("sourceLabel") or "").lower()
    by_xero = "xero" in label if label else str(newest.get("sourceId") or "") in {str(i) for i in source_ids}
    if newest.get("sourceType") != "INTEGRATION" or not by_xero:
        return NOT_XERO, "", source
    for entry_when, entry in timed[1:]:
        value = str(entry.get("value") or "").strip()
        if entry_when >= INCIDENT_FROM:
            if value:
                return CHANGED_DURING, "", source        # a value written during the incident: a person checks
            continue
        if value:
            return (WOULD_RESTORE, value, source) if "@" in value else (NO_PRIOR, "", source)
    return NO_PRIOR, "", source


def candidates(hubspot) -> list:
    since = str(int(INCIDENT_FROM.timestamp() * 1000))
    return hubspot.search_contacts([{"propertyName": "email", "operator": "NOT_HAS_PROPERTY"},
                                    {"propertyName": "lastmodifieddate", "operator": "GTE", "value": since}],
                                   ["hs_object_id"])


def run(hubspot, *, confirm: bool = False, writer=None, reports_dir=None, sleep=time.sleep, source_ids=()) -> dict:
    ids = [str(c["id"]) for c in candidates(hubspot)]
    rows, values = [], {}
    for start in range(0, len(ids), BATCH):
        chunk = ids[start:start + BATCH]
        found = hubspot.contacts_email_history(chunk)
        for cid in chunk:
            if cid not in found:
                rows.append([cid, NO_HISTORY, ""])
                continue
            status, value, source = decide(*found[cid], source_ids=source_ids)
            rows.append([cid, status, source])
            if value:
                values[cid] = value
    if confirm and values:
        writer = writer or hubspot
        by_id = {r[0]: r for r in rows}
        pending = list(values)
        for start in range(0, len(pending), BATCH):
            chunk = pending[start:start + BATCH]
            fresh = hubspot.contacts_email_history(chunk)            # read again just before writing
            for cid in chunk:
                if cid not in fresh:
                    by_id[cid][1] = NOT_REREAD                        # unreadable just before writing: leave it
                    continue
                if str(fresh[cid][0] or "").strip():
                    by_id[cid][1] = HAS_EMAIL                         # set since the plan: leave it
                    continue
                try:
                    writer.write_restored_email(cid, values[cid])    # one PATCH, never retried
                    by_id[cid][1] = RESTORED
                except Exception as exc:  # noqa: BLE001 - one contact must not stop the run
                    code = getattr(exc, "status_code", None)
                    by_id[cid][1] = CONFLICT if code == 409 else FAILED
                    logger.warning("email-restore: contact=%s not restored (%s, HTTP %s)", cid, type(exc).__name__,
                                   code)
                sleep(WRITE_PAUSE_SECONDS)
    target_dir = Path(reports_dir or REPORTS_DIR)
    target_dir.mkdir(parents=True, exist_ok=True)
    tag = "" if confirm else "_dryrun"
    report = target_dir / f"email_restore{tag}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    with report.open("w", newline="", encoding="utf-8") as handle:
        out = csv.writer(handle)
        out.writerow(["contact_id", "status", "blanked_by"])
        out.writerows(sorted(rows, key=lambda r: (r[1], r[0])))
    counts: dict = {}
    for row in rows:
        counts[row[1]] = counts.get(row[1], 0) + 1
    mode = "live" if confirm else "dry_run"
    logger.info("email-restore: mode=%s contacts=%d %s", mode, len(ids), dict(sorted(counts.items())))
    return {"mode": mode, "contacts": len(ids), "counts": dict(sorted(counts.items())), "report": str(report),
            "next": "check conflict/failed rows in the CSV by hand" if confirm
                    else "check the blanked_by column and counts, then run again with --confirm"}
