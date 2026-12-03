"""Queue of verified Famly webhook events: var/famly_sync.sqlite3 (FAMLY_SYNC_STORE_PATH), gitignored.

Ids, event names and times only: never a name, email, phone, address or date of birth.

famly_events
    event_id (unique: Famly's eventId, else a hash of the body; a resend is dropped),
    site, object_type, operation, child_id, contact_id, status, received_at, updated_at
    status: queued | done | skipped | failed   (the child sync worker, child_sync.py, moves Child events on)
    note: a code and HubSpot property NAMES only (e.g. `patched:child_first_name`), never a value
famly_flags
    child_id, code, first_seen: a Slack flag already posted (contact_sync.py: several Famly bill payers), so it is
    posted once; cleared when the child is back to one payer
"""

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_STORE_PATH = Path(__file__).resolve().parents[2] / "var" / "famly_sync.sqlite3"
QUEUED, DONE, SKIPPED, FAILED = "queued", "done", "skipped", "failed"
DRY_CHECKED = "dry_checked"   # a sync_child result only, never a stored status: the events stay queued
DRY_NOTE_PREFIX = "dry:"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS famly_events (
    event_id TEXT PRIMARY KEY,
    site TEXT NOT NULL,
    object_type TEXT,
    operation TEXT,
    child_id TEXT,
    contact_id TEXT,
    status TEXT NOT NULL,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS famly_events_status ON famly_events (status, received_at);
CREATE TABLE IF NOT EXISTS famly_flags (
    child_id TEXT NOT NULL,
    code TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    PRIMARY KEY (child_id, code)
);
"""


def store_path() -> Path:
    return Path(os.environ.get("FAMLY_SYNC_STORE_PATH") or DEFAULT_STORE_PATH)


@contextmanager
def connect(path: Path | None = None):
    path = Path(path or store_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_SCHEMA)
        if "note" not in {row[1] for row in conn.execute("PRAGMA table_info(famly_events)")}:
            conn.execute("ALTER TABLE famly_events ADD COLUMN note TEXT")   # a store made by famly-sync-intake
        yield conn
        conn.commit()
    finally:
        conn.close()


def enqueue(event_id: str, site: str, object_type, operation, child_id, contact_id,
            path: Path | None = None) -> bool:
    """True when queued; False when this event id was already seen (Famly resend)."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with connect(path) as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO famly_events (event_id, site, object_type, operation, child_id, contact_id,"
            " status, received_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (event_id, site, object_type, operation, child_id, contact_id, QUEUED, now, now))
        return cur.rowcount == 1


def counts(path: Path | None = None) -> dict:
    """{status: {site.object_type.operation: n}} for the status command."""
    out: dict = {}
    with connect(path) as conn:
        for row in conn.execute("SELECT status, site, object_type, operation, COUNT(*) n FROM famly_events"
                                " GROUP BY status, site, object_type, operation"):
            key = f"{row['site']}.{row['object_type']}.{row['operation']}"
            out.setdefault(row["status"], {})[key] = row["n"]
    return out


def queued_events(object_type: str, limit: int = 200, path: Path | None = None,
                  unchecked_only: bool = False) -> list[dict]:
    """Queued events of one object type (case-insensitive, with or without Famly's `Event` suffix: Famly sends
    `ChildEvent` / `ContactEvent`, seen live 2026-12-03), oldest first: event id and child/contact ids only.
    `unchecked_only` (dry runs) leaves out queued events a dry run already checked (note `dry:...`)."""
    sql = ("SELECT event_id, site, child_id, contact_id FROM famly_events WHERE status = ?"
           " AND lower(object_type) IN (lower(?), lower(?) || 'event')")
    params: list = [QUEUED, object_type, object_type]
    if unchecked_only:
        sql += " AND (note IS NULL OR substr(note, 1, ?) != ?)"
        params += [len(DRY_NOTE_PREFIX), DRY_NOTE_PREFIX]
    with connect(path) as conn:
        rows = conn.execute(sql + " ORDER BY received_at, event_id LIMIT ?", (*params, int(limit))).fetchall()
    return [dict(row) for row in rows]


def mark_dry_checked(event_ids, note: str, path: Path | None = None) -> None:
    """A dry run that would have patched: the events STAY queued for the first live run (Drew 2026-12-03).
    Only the note (`dry:<property names>`) and updated_at change, so later dry runs skip them."""
    if not note.startswith(DRY_NOTE_PREFIX):
        raise ValueError("a dry-checked note must start with 'dry:'")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with connect(path) as conn:
        conn.executemany("UPDATE famly_events SET note = ?, updated_at = ? WHERE event_id = ? AND status = ?",
                         [(note[:200], now, e, QUEUED) for e in event_ids])


def dry_checked_count(path: Path | None = None) -> int:
    """Queued events a dry run would have patched (they wait for live)."""
    with connect(path) as conn:
        return conn.execute("SELECT COUNT(*) FROM famly_events WHERE status = ? AND substr(note, 1, ?) = ?",
                            (QUEUED, len(DRY_NOTE_PREFIX), DRY_NOTE_PREFIX)).fetchone()[0]


def finish(event_ids, status: str, note: str = "", path: Path | None = None) -> None:
    """Move queued events on (done | skipped | failed). `note` is a code and property names only."""
    if status not in (DONE, SKIPPED, FAILED):
        raise ValueError(f"unknown status {status!r}")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with connect(path) as conn:
        conn.executemany("UPDATE famly_events SET status = ?, note = ?, updated_at = ? WHERE event_id = ?"
                         " AND status = ?", [(status, note[:200], now, e, QUEUED) for e in event_ids])


def flag_once(child_id: str, code: str, path: Path | None = None) -> bool:
    """True the first time (child, code) is flagged (post the Slack flag); False while it is still recorded."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with connect(path) as conn:
        cur = conn.execute("INSERT OR IGNORE INTO famly_flags (child_id, code, first_seen) VALUES (?,?,?)",
                           (child_id, code, now))
        return cur.rowcount == 1


def clear_flag(child_id: str, code: str, path: Path | None = None) -> None:
    with connect(path) as conn:
        conn.execute("DELETE FROM famly_flags WHERE child_id = ? AND code = ?", (child_id, code))
