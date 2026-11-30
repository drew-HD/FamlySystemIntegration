"""The plan update store: one row per proposed update, in var/ (gitignored).

Holds ids, dates and the exact request body that was previewed (ids only, no names), so a commit
writes precisely what was approved. Status moves one way:

    previewed -> approved -> committing -> committed | needs_attention | failed
    previewed -> rejected

`claim_for_commit` is the only way into `committing` and is atomic, so a double click or two workers
cannot write twice. Nothing is ever retried: a failed or needs_attention row stays as it is.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

PREVIEWED, APPROVED, COMMITTING = "previewed", "approved", "committing"
COMMITTED, NEEDS_ATTENTION, FAILED, REJECTED = "committed", "needs_attention", "failed", "rejected"
TTL_HOURS = 96  # same approval window as plan previews

_DEFAULT = Path(__file__).resolve().parents[2] / "var" / "plan_updates.sqlite3"


@dataclass
class Update:
    update_id: str
    child_id: str
    effective_date: str
    old_plan_id: str
    fingerprint: str
    body: dict
    status: str
    created_at: str
    approved_by: str | None = None
    detail: str | None = None

    @property
    def is_expired(self) -> bool:
        created = datetime.fromisoformat(self.created_at)
        return datetime.now(timezone.utc) - created > timedelta(hours=TTL_HOURS)


def path() -> Path:
    return Path(os.environ.get("PLAN_UPDATE_STORE_PATH") or _DEFAULT)


def _connect() -> sqlite3.Connection:
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(target)
    connection.row_factory = sqlite3.Row
    connection.execute(
        "CREATE TABLE IF NOT EXISTS plan_updates (update_id TEXT PRIMARY KEY, child_id TEXT NOT NULL, "
        "effective_date TEXT NOT NULL, old_plan_id TEXT NOT NULL, fingerprint TEXT NOT NULL, "
        "body TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, approved_by TEXT, detail TEXT)")
    return connection


def save(update: Update) -> None:
    with _connect() as c:
        c.execute("INSERT INTO plan_updates VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (update.update_id, update.child_id, update.effective_date, update.old_plan_id,
                   update.fingerprint, json.dumps(update.body), update.status, update.created_at,
                   update.approved_by, update.detail))


def get(update_id: str) -> Update | None:
    with _connect() as c:
        row = c.execute("SELECT * FROM plan_updates WHERE update_id = ?", (update_id,)).fetchone()
    if row is None:
        return None
    values = dict(row)
    values["body"] = json.loads(values["body"])
    return Update(**values)


def move(update_id: str, from_status: str, to_status: str, *, approved_by: str | None = None,
         detail: str | None = None) -> bool:
    """Atomic compare-and-set. True only for the caller that moved the row."""
    with _connect() as c:
        cursor = c.execute(
            "UPDATE plan_updates SET status = ?, approved_by = COALESCE(?, approved_by), "
            "detail = COALESCE(?, detail) WHERE update_id = ? AND status = ?",
            (to_status, approved_by, detail, update_id, from_status))
        return cursor.rowcount == 1


def claim_for_commit(update_id: str) -> bool:
    return move(update_id, APPROVED, COMMITTING)
