"""Tell customer service (SLACK_CHANNEL_ID) about ad hoc requests parents make in Famly. Read-only against Famly.

run_pass (every 10 min, cron):
  1. read every pending purchase (approved:false, then approvedAt and rejectedAt both empty);
  2. post each one not seen before and record it (a failed post is not recorded, so the next pass retries);
     with baseline=True record without posting (first run, so the channel is not flooded);
  3. for each recorded pending request no longer pending, look it up among approved and rejected purchases and
     edit its message (approved / rejected by whom, the rejection note), or "no longer pending" when in neither.
  A failed Famly read stops the pass before anything is posted or edited.
digest (07:30 London): one message listing every request still pending, or that none are.

Child names go to Slack only (CLAUDE.md Slack exception); logs and the store carry ids only.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from core.worker_loop import file_lock
from integrations import slack

from . import reads, store

logger = logging.getLogger(__name__)
LONDON = ZoneInfo("Europe/London")
LOCK_PATH = Path(__file__).resolve().parents[2] / "var" / "adhoc_requests.lock"
FAMLY_CHILD_URL = "https://app.famly.co/#/account/childProfile/{child_id}/activity"
_PHONE = re.compile(r"\+?\(?\d(?:[ \-.()]{0,2}\d){9,}")   # 10+ digits with separators (a date has 8)


def enabled() -> bool:
    return os.environ.get("ADHOC_REQUEST_NOTIFY", "").strip().lower() == "on"


# --------------------------------------------------------------------------- messages
def _esc(text) -> str:
    one = " ".join(str(text or "").split())
    return one.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _note(text) -> str:
    """Parents' free text: escaped, capped, and anything that looks like a phone number removed."""
    one = " ".join(str(text or "").split())[:300]
    return _esc(_PHONE.sub("[number removed]", one))


def _day(value: str) -> str:
    try:
        return date.fromisoformat(value).strftime("%a %-d %b %Y")
    except (TypeError, ValueError):
        return str(value)


def _when(value) -> str:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.astimezone(LONDON).strftime("%a %-d %b %H:%M")
    except ValueError:
        return str(value or "?")


def _body(p: reads.Purchase) -> list[str]:
    room = f", {_esc(p.room)}" if p.room else ""
    lines = [f"• Child: {_esc(p.child_name) or 'unknown'} ({_esc(p.site)}{room})"]
    lines += [f"• {_day(b.day)}: {_esc(b.label)}" for b in p.bookings] or ["• No sessions or products on the request"]
    if p.total:
        lines.append(f"• Total: £{_esc(p.total)}")
    if p.note:
        lines.append(f"• Note: {_note(p.note)}")
    lines.append(f"• Requested {_when(p.created_at)}")
    if p.child_id:
        lines.append(f"<{FAMLY_CHILD_URL.format(child_id=p.child_id)}|Open the child in Famly>")
    return lines


def new_text(p: reads.Purchase) -> str:
    return "\n".join([":bell: *New ad hoc request, waiting for approval in Famly*"] + _body(p))


def resolved_text(p: reads.Purchase | None, status: str) -> str:
    if status == store.APPROVED:
        head = f":white_check_mark: *Ad hoc request approved* by {_esc(p.approved_by) or 'someone'}, {_when(p.approved_at)}"
    elif status == store.REJECTED:
        head = f":x: *Ad hoc request rejected* by {_esc(p.rejected_by) or 'someone'}, {_when(p.rejected_at)}"
        if p.rejection_message:
            head += f"\n• Reason: {_note(p.rejection_message)}"
    else:
        return ":heavy_minus_sign: *Ad hoc request no longer pending in Famly* (not found among approved or "\
               "rejected purchases; it may have been deleted)"
    return "\n".join([head] + _body(p))


def digest_text(pending: list[reads.Purchase], today: date) -> str:
    if not pending:
        return ":sunrise: *Ad hoc requests waiting for approval:* none outstanding."
    lines = [f":sunrise: *Ad hoc requests waiting for approval: {len(pending)}*"]
    for p in sorted(pending, key=lambda x: x.created_at or ""):
        days = ", ".join(f"{_day(b.day)} {_esc(b.label)}" for b in p.bookings) or "no sessions"
        try:
            waited = (today - datetime.fromisoformat(p.created_at.replace("Z", "+00:00")).astimezone(LONDON).date()).days
            wait = "today" if waited <= 0 else f"waiting {waited} day{'s' if waited != 1 else ''}"
        except (AttributeError, ValueError):
            wait = "waiting"
        lines.append(f"• {_esc(p.child_name) or 'unknown'} ({_esc(p.site)}): {days} ({wait})")
    return "\n".join(lines)


# --------------------------------------------------------------------------- passes
class SlackNotifier:
    def post(self, text: str) -> str | None:
        return slack.post_text_ref(text, label="adhoc request")

    def update(self, ref: str, text: str) -> bool:
        return slack.chat_update(ref, text, label="adhoc request")

    def notice(self, text: str) -> bool:
        return slack.post_notice(text)


def run_pass(client, notifier, *, baseline: bool = False, db=None) -> dict:
    counts = {"pending": 0, "posted": 0, "recorded": 0, "post_failed": 0, "resolved": 0}
    pending = [p for p in reads.fetch(client, approved=False) if p.pending]
    counts["pending"] = len(pending)
    known = store.known_ids(db)
    for p in pending:
        if p.id in known:
            continue
        if baseline:
            store.add(p.id, p.child_id, None, db)
            counts["recorded"] += 1
            continue
        ref = notifier.post(new_text(p))
        if ref:
            store.add(p.id, p.child_id, ref, db)
            counts["posted"] += 1
            logger.info("ADHOC REQUEST purchase=%s child=%s posted", p.id, p.child_id)
        else:
            counts["post_failed"] += 1
            logger.warning("ADHOC REQUEST purchase=%s child=%s post failed; retried next pass", p.id, p.child_id)

    still = {p.id for p in pending}
    open_rows = [r for r in store.pending_rows(db) if r["purchase_id"] not in still]
    if open_rows:
        approved_list, approved_complete = reads.fetch_all(client, approved=True, max_pages=5)
        rejected_list, rejected_complete = reads.fetch_all(client, rejected=True, max_pages=5)
        approved = {p.id: p for p in approved_list}
        rejected = {p.id: p for p in rejected_list}
        lookup_complete = approved_complete and rejected_complete
        for row in open_rows:
            pid = row["purchase_id"]
            if pid in approved:
                status, p = store.APPROVED, approved[pid]
            elif pid in rejected:
                status, p = store.REJECTED, rejected[pid]
            elif lookup_complete:
                status, p = store.GONE, None
            else:   # the look-up was cut off: it may be resolved further back; ask again next pass
                logger.info("ADHOC REQUEST purchase=%s not found in a cut-off look-up; left pending", pid)
                continue
            if row["slack_ref"] and not notifier.update(row["slack_ref"], resolved_text(p, status)):
                logger.warning("ADHOC REQUEST purchase=%s message not updated; retried next pass", pid)
                continue
            store.set_status(pid, status, db)
            counts["resolved"] += 1
            logger.info("ADHOC REQUEST purchase=%s child=%s %s", pid, row["child_id"], status)
    return counts


def run_digest(client, notifier, today: date | None = None) -> int:
    pending = [p for p in reads.fetch(client, approved=False) if p.pending]
    today = today or datetime.now(timezone.utc).astimezone(LONDON).date()
    if not notifier.notice(digest_text(pending, today)):
        logger.warning("ADHOC REQUEST digest not posted")
    return len(pending)


def locked(fn):
    """Run fn() under the file lock; None when another run holds it."""
    with file_lock(LOCK_PATH) as held:
        return fn() if held else None
