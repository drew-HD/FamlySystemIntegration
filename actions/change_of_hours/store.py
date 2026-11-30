"""Change of hours jobs: their OWN SQLite file (var/change_of_hours_jobs.sqlite3, gitignored).

Rows hold ids, codes, dates and a hash of the HubSpot inputs only: never a name, email, phone, address or
date of birth.

    status: queued | awaiting_approval | approved | committing | done | dry_done | needs_attention | held | rejected
      queued             the webhook arrived; the worker reads the deal and previews on its next run
      awaiting_approval  the Slack approval is posted (approval_nonce set)
      approved           Approve was clicked; the worker commits on its next run, re-checking everything
      committing         claimed for the write (atomic); never retried
      held               a person must look (hold_code says why); nothing was written. Enqueue again to retry.
    ONE ACTIVE JOB PER DEAL (unique partial index): active = queued, awaiting_approval, approved, committing.
"""

import os
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_STORE_PATH = Path(__file__).resolve().parents[2] / "var" / "change_of_hours_jobs.sqlite3"

QUEUED, AWAITING_APPROVAL, APPROVED, COMMITTING = "queued", "awaiting_approval", "approved", "committing"
DONE, DRY_DONE, NEEDS_ATTENTION, HELD, REJECTED = "done", "dry_done", "needs_attention", "held", "rejected"
ACTIVE = (QUEUED, AWAITING_APPROVAL, APPROVED, COMMITTING)

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS coh_jobs (
    id TEXT PRIMARY KEY,
    deal_id TEXT NOT NULL,
    status TEXT NOT NULL,
    hold_code TEXT,
    child_id TEXT,
    effective_date TEXT,
    inputs_hash TEXT,
    update_id TEXT,
    approval_nonce TEXT,
    slack_ref TEXT,
    source TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS coh_one_active_per_deal ON coh_jobs (deal_id)
    WHERE status IN ({", ".join(repr(s) for s in ACTIVE)});
"""

_FIELDS = {"status", "hold_code", "child_id", "effective_date", "inputs_hash", "update_id", "approval_nonce",
           "slack_ref"}

CREATED, ALREADY_ACTIVE = "created", "already_active"


@dataclass
class Job:
    id: str
    deal_id: str
    status: str
    hold_code: str | None
    child_id: str | None
    effective_date: str | None
    inputs_hash: str | None
    update_id: str | None
    approval_nonce: str | None
    slack_ref: str | None
    source: str | None
    created_at: str
    updated_at: str


def store_path() -> Path:
    raw = os.environ.get("CHANGE_OF_HOURS_STORE_PATH", "").strip()
    return Path(raw) if raw else DEFAULT_STORE_PATH


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def _open():
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript(_SCHEMA)
        yield connection
    finally:
        connection.close()


def _job(row) -> Job | None:
    return Job(**dict(row)) if row else None


def _active(c, deal_id):
    return c.execute(f"SELECT * FROM coh_jobs WHERE deal_id=? AND status IN ({','.join('?' * len(ACTIVE))})",
                     (deal_id, *ACTIVE)).fetchone()


def enqueue(deal_id: str, source: str = "cli") -> tuple[str, Job]:
    """One active job per deal. A finished deal may be queued again (a later change of hours); a repeat
    for the same date is refused by plan_update (the date is then on the new plan's own start)."""
    with _open() as c:
        row = _active(c, deal_id)
        if row:
            return ALREADY_ACTIVE, _job(row)
        job_id, now = str(uuid.uuid4()), _now()
        try:
            c.execute("INSERT INTO coh_jobs (id, deal_id, status, source, created_at, updated_at) "
                      "VALUES (?, ?, ?, ?, ?, ?)", (job_id, deal_id, QUEUED, source, now, now))
        except sqlite3.IntegrityError:  # a concurrent enqueue won
            return ALREADY_ACTIVE, _job(_active(c, deal_id))
        return CREATED, _job(c.execute("SELECT * FROM coh_jobs WHERE id=?", (job_id,)).fetchone())


def get(job_id: str) -> Job | None:
    with _open() as c:
        return _job(c.execute("SELECT * FROM coh_jobs WHERE id=?", (job_id,)).fetchone())


def jobs(statuses=ACTIVE) -> list[Job]:
    with _open() as c:
        rows = c.execute(f"SELECT * FROM coh_jobs WHERE status IN ({','.join('?' * len(statuses))}) "
                         "ORDER BY created_at", tuple(statuses)).fetchall()
    return [_job(r) for r in rows]


def transition(job_id: str, from_status: str, to_status: str, **fields) -> bool:
    """Atomic compare-and-set: True only for the caller that moved the job."""
    bad = set(fields) - _FIELDS
    if bad:
        raise ValueError(f"not updatable: {sorted(bad)}")
    fields["status"] = to_status
    sets = ", ".join(f"{k}=?" for k in fields)
    with _open() as c:
        cursor = c.execute(f"UPDATE coh_jobs SET {sets}, updated_at=? WHERE id=? AND status=?",
                           (*fields.values(), _now(), job_id, from_status))
        return cursor.rowcount == 1


def status_counts() -> dict:
    with _open() as c:
        return {r["status"]: r["n"] for r in c.execute("SELECT status, COUNT(*) n FROM coh_jobs GROUP BY status")}
