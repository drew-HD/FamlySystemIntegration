"""Bill payer codes: var/xero_sync.sqlite3 (XERO_SYNC_STORE_PATH), gitignored.

One row per Famly bill payer: its BP code (BP0001CW = BP + 4 digits counted per site + the URN site code), the Xero
contact it is linked to, and its status. Ids, codes and short outcome codes only: never a name or an email.

Duplicate Famly bill payers (same name and email, e.g. tax-free childcare per child; Drew 2026-12-10) share ONE
code and Xero contact: the extra payer gets a shared_codes row pointing at the primary payer, never a code of its own.

A number is never reused: (site, number) is UNIQUE and allocation takes MAX(number) + 1 inside one IMMEDIATE
transaction, so two runs can never hand out the same code. A row is never deleted.
"""

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_STORE_PATH = Path(__file__).resolve().parents[2] / "var" / "xero_sync.sqlite3"
MAX_NUMBER = 9999

PENDING, LINKED, HELD, SHARED = "pending", "linked", "held", "shared"

SCHEMA = """
CREATE TABLE IF NOT EXISTS bill_payer_codes (
    bill_payer_id   TEXT PRIMARY KEY,
    site            TEXT NOT NULL,
    number          INTEGER,
    code            TEXT UNIQUE,
    xero_contact_id TEXT,
    status          TEXT NOT NULL,
    note            TEXT,
    updated_at      TEXT NOT NULL,
    UNIQUE (site, number)
);
CREATE TABLE IF NOT EXISTS shared_codes (
    bill_payer_id         TEXT PRIMARY KEY,
    primary_bill_payer_id TEXT NOT NULL,
    site                  TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);
"""


def store_path() -> Path:
    return Path(os.environ.get("XERO_SYNC_STORE_PATH", "").strip() or DEFAULT_STORE_PATH)


@contextmanager
def connect(path: Path | None = None):
    path = Path(path or store_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        yield conn
    finally:
        conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def format_code(number: int, suffix: str) -> str:
    if not 1 <= number <= MAX_NUMBER or len(suffix) != 2 or not suffix.isalpha():
        raise ValueError("bill payer code out of range")
    return f"BP{number:04d}{suffix.upper()}"


def get(bill_payer_id: str, path: Path | None = None) -> dict | None:
    with connect(path) as conn:
        row = conn.execute("SELECT * FROM bill_payer_codes WHERE bill_payer_id = ?", (bill_payer_id,)).fetchone()
    return dict(row) if row else None


def all_rows(path: Path | None = None) -> list[dict]:
    with connect(path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM bill_payer_codes ORDER BY site, number")]


def allocate(bill_payer_id: str, site: str, suffix: str, path: Path | None = None) -> str:
    """The bill payer's code: the one it already has, else the site's next number, stored as PENDING before any
    Xero write. Atomic (BEGIN IMMEDIATE)."""
    with connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT code FROM bill_payer_codes WHERE bill_payer_id = ?", (bill_payer_id,)).fetchone()
            if row and row["code"]:
                conn.execute("COMMIT")
                return row["code"]
            top = conn.execute("SELECT COALESCE(MAX(number), 0) FROM bill_payer_codes WHERE site = ?",
                               (site,)).fetchone()[0]
            code = format_code(top + 1, suffix)
            if row:  # a held row with no code yet
                conn.execute("UPDATE bill_payer_codes SET number = ?, code = ?, status = ?, note = NULL, "
                             "updated_at = ? WHERE bill_payer_id = ?", (top + 1, code, PENDING, _now(), bill_payer_id))
            else:
                conn.execute("INSERT INTO bill_payer_codes (bill_payer_id, site, number, code, status, updated_at) "
                             "VALUES (?, ?, ?, ?, ?, ?)", (bill_payer_id, site, top + 1, code, PENDING, _now()))
            conn.execute("COMMIT")
            return code
        except Exception:
            conn.execute("ROLLBACK")
            raise


def mark_linked(bill_payer_id: str, contact_id: str, path: Path | None = None) -> None:
    with connect(path) as conn:
        conn.execute("UPDATE bill_payer_codes SET xero_contact_id = ?, status = ?, note = NULL, updated_at = ? "
                     "WHERE bill_payer_id = ? AND code IS NOT NULL", (contact_id, LINKED, _now(), bill_payer_id))


def mark_held(bill_payer_id: str, site: str, note: str, path: Path | None = None) -> bool:
    """Record a hold (keeps any code already given). True when the note is new or changed (= post to Slack)."""
    with connect(path) as conn:
        row = conn.execute("SELECT status, note FROM bill_payer_codes WHERE bill_payer_id = ?",
                           (bill_payer_id,)).fetchone()
        if row and row["status"] == HELD and row["note"] == note:
            return False
        if row:
            conn.execute("UPDATE bill_payer_codes SET status = ?, note = ?, updated_at = ? WHERE bill_payer_id = ?",
                         (HELD, note, _now(), bill_payer_id))
        else:
            conn.execute("INSERT INTO bill_payer_codes (bill_payer_id, site, status, note, updated_at) "
                         "VALUES (?, ?, ?, ?, ?)", (bill_payer_id, site, HELD, note, _now()))
        return True


def set_shared(bill_payer_id: str, primary_bill_payer_id: str, site: str, path: Path | None = None) -> None:
    """Record the share; a codeless row of its own (an earlier hold) is marked shared so its status is not stale."""
    with connect(path) as conn:
        conn.execute("UPDATE bill_payer_codes SET status = ?, note = NULL, updated_at = ? "
                     "WHERE bill_payer_id = ? AND code IS NULL", (SHARED, _now(), bill_payer_id))
        conn.execute("INSERT INTO shared_codes (bill_payer_id, primary_bill_payer_id, site, updated_at) "
                     "VALUES (?, ?, ?, ?) ON CONFLICT(bill_payer_id) DO UPDATE SET "
                     "primary_bill_payer_id = excluded.primary_bill_payer_id, updated_at = excluded.updated_at",
                     (bill_payer_id, primary_bill_payer_id, site, _now()))


def shared_primary(bill_payer_id: str, path: Path | None = None) -> str:
    with connect(path) as conn:
        row = conn.execute("SELECT primary_bill_payer_id FROM shared_codes WHERE bill_payer_id = ?",
                           (bill_payer_id,)).fetchone()
    return row["primary_bill_payer_id"] if row else ""


def code_for(bill_payer_id: str, path: Path | None = None) -> str:
    """The code a Famly bill payer's invoices use: its own, else its primary's (shared). "" when none."""
    own = get(bill_payer_id, path)
    if own and own.get("code"):
        return own["code"]
    primary = shared_primary(bill_payer_id, path)
    return ((get(primary, path) or {}).get("code") or "") if primary else ""
