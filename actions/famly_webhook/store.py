"""Queue of verified Famly webhook events: var/famly_sync.sqlite3 (FAMLY_SYNC_STORE_PATH), gitignored.

Ids, event names and times only: never a name, email, phone, address or date of birth.

famly_events
    event_id (unique: Famly's eventId, else a hash of the body; a resend is dropped),
    site, object_type, operation, child_id, contact_id, status, received_at, updated_at
    status: queued | done | skipped | failed   (the sync worker in a later branch moves them on)
"""

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_STORE_PATH = Path(__file__).resolve().parents[2] / "var" / "famly_sync.sqlite3"
QUEUED, DONE, SKIPPED, FAILED = "queued", "done", "skipped", "failed"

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
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS famly_events_status ON famly_events (status, received_at);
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
