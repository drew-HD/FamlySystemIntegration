"""Which Famly purchase requests have been told to Slack: var/adhoc_requests.sqlite3 (gitignored).

adhoc_requests: purchase_id (PK), child_id, status, slack_ref, created_at, updated_at.
    status: pending | approved | rejected | gone (no longer pending, found in neither list)
    slack_ref: `channel:ts` of the post, or NULL for a request recorded by --baseline (never posted).
Ids only: never a name, note or amount.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "var" / "adhoc_requests.sqlite3"
PENDING, APPROVED, REJECTED, GONE = "pending", "approved", "rejected", "gone"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS adhoc_requests (
    purchase_id TEXT PRIMARY KEY,
    child_id TEXT,
    status TEXT NOT NULL,
    slack_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)"""


def path() -> Path:
    return Path(os.environ.get("ADHOC_REQUESTS_STORE_PATH", "").strip() or DEFAULT_PATH)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def _conn(db: Path | None = None):
    db = Path(db or path())
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(_SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def known_ids(db=None) -> set[str]:
    with _conn(db) as c:
        return {r[0] for r in c.execute("SELECT purchase_id FROM adhoc_requests")}


def pending_rows(db=None) -> list[sqlite3.Row]:
    with _conn(db) as c:
        return list(c.execute("SELECT * FROM adhoc_requests WHERE status = ?", (PENDING,)))


def add(purchase_id: str, child_id: str, slack_ref: str | None, db=None) -> None:
    now = _now()
    with _conn(db) as c:
        c.execute("INSERT OR IGNORE INTO adhoc_requests VALUES (?, ?, ?, ?, ?, ?)",
                  (purchase_id, child_id, PENDING, slack_ref, now, now))


def set_status(purchase_id: str, status: str, db=None) -> None:
    with _conn(db) as c:
        c.execute("UPDATE adhoc_requests SET status = ?, updated_at = ? WHERE purchase_id = ?",
                  (status, _now(), purchase_id))


def counts(db=None) -> dict:
    with _conn(db) as c:
        return dict(c.execute("SELECT status, COUNT(*) FROM adhoc_requests GROUP BY status").fetchall())
