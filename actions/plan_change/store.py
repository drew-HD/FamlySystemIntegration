"""Plan change jobs: their OWN SQLite file (var/plan_changes.sqlite3, gitignored; PLAN_CHANGE_STORE_PATH).

Rows hold ids, codes and statuses only: never a name, email or date of birth.

plan_change_jobs
    id, deal_id, kind, status, hold_code, update_id, approval_nonce, slack_ref, source, created_at, updated_at
    kind: change_of_hours | funding_reconfirmation | advanced_fee_extension | leave_date
    status: waiting | awaiting_approval | approved | done | held | rejected
      waiting            queued; the worker reads the deal and previews the change
      awaiting_approval  the Slack approval is posted (update_id = the plan_update row that was previewed)
      approved           Approve was clicked (the plan_update row is approved too); the worker's next pass commits it
      done               the new plan was written to Famly and read back (deal famly_change_of_hours_status=applied)
      held               a person must look (hold_code says why). Not active: a new webhook makes a new job.
    ONE ACTIVE JOB PER DEAL AND KIND (unique partial index): active = waiting, awaiting_approval, approved.
"""

import os
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_STORE_PATH = Path(__file__).resolve().parents[2] / "var" / "plan_changes.sqlite3"

WAITING, AWAITING_APPROVAL, APPROVED, HELD, REJECTED = "waiting", "awaiting_approval", "approved", "held", "rejected"
DONE = "done"
ACTIVE = (WAITING, AWAITING_APPROVAL, APPROVED)
CREATED, ALREADY_ACTIVE = "created", "already_active"

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS plan_change_jobs (
    id TEXT PRIMARY KEY,
    deal_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    hold_code TEXT,
    update_id TEXT,
    approval_nonce TEXT,
    slack_ref TEXT,
    source TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS plan_change_one_active ON plan_change_jobs (deal_id, kind)
    WHERE status IN ({", ".join(repr(s) for s in ACTIVE)});
"""
_FIELDS = {"hold_code", "update_id", "approval_nonce", "slack_ref"}


@dataclass
class Job:
    id: str
    deal_id: str
    kind: str
    status: str
    hold_code: str | None
    update_id: str | None
    approval_nonce: str | None
    slack_ref: str | None
    source: str | None
    created_at: str
    updated_at: str


def store_path() -> Path:
    raw = os.environ.get("PLAN_CHANGE_STORE_PATH", "").strip()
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
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(_SCHEMA)
        yield connection
    finally:
        connection.close()


def _job(row) -> Job | None:
    return Job(**dict(row)) if row else None


def _active(c, deal_id: str, kind: str):
    return c.execute(f"SELECT * FROM plan_change_jobs WHERE deal_id=? AND kind=? AND status IN "
                     f"({','.join('?' * len(ACTIVE))})", (deal_id, kind, *ACTIVE)).fetchone()


def enqueue(deal_id: str, kind: str, source: str = "cli") -> tuple[str, Job]:
    """One active job per deal and kind; a second webhook while one is active changes nothing."""
    with _open() as c:
        if (row := _active(c, deal_id, kind)) is not None:
            return ALREADY_ACTIVE, _job(row)
        job_id, now = str(uuid.uuid4()), _now()
        try:
            c.execute("INSERT INTO plan_change_jobs (id, deal_id, kind, status, source, created_at, updated_at) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?)", (job_id, deal_id, kind, WAITING, source, now, now))
        except sqlite3.IntegrityError:  # a concurrent enqueue won
            return ALREADY_ACTIVE, _job(_active(c, deal_id, kind))
        return CREATED, _job(c.execute("SELECT * FROM plan_change_jobs WHERE id=?", (job_id,)).fetchone())


def get(job_id: str) -> Job | None:
    with _open() as c:
        return _job(c.execute("SELECT * FROM plan_change_jobs WHERE id=?", (job_id,)).fetchone())


def jobs(statuses=ACTIVE) -> list[Job]:
    with _open() as c:
        rows = c.execute(f"SELECT * FROM plan_change_jobs WHERE status IN ({','.join('?' * len(statuses))}) "
                         "ORDER BY created_at", tuple(statuses)).fetchall()
    return [_job(r) for r in rows]


def transition(job_id: str, from_status: str, to_status: str, **fields) -> bool:
    """Atomic: only if the job is still in `from_status`."""
    bad = set(fields) - _FIELDS
    if bad:
        raise ValueError(f"not updatable: {sorted(bad)}")
    with _open() as c:
        sets = "".join(f", {k}=?" for k in fields)
        cur = c.execute(f"UPDATE plan_change_jobs SET status=?{sets}, updated_at=? WHERE id=? AND status=?",
                        (to_status, *fields.values(), _now(), job_id, from_status))
        return cur.rowcount == 1


def status_counts() -> dict[str, int]:
    with _open() as c:
        return {r[0]: r[1] for r in c.execute("SELECT status, COUNT(*) FROM plan_change_jobs GROUP BY status")}
