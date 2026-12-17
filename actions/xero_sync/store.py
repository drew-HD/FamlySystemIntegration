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
CREATE TABLE IF NOT EXISTS invoices (
    famly_invoice_id TEXT PRIMARY KEY,
    site             TEXT NOT NULL,
    invoice_no       TEXT,
    xero_invoice_id  TEXT,
    status           TEXT NOT NULL,
    note             TEXT,
    total_cents      INTEGER,
    fee_month        TEXT,
    fee_7100_cents   INTEGER NOT NULL DEFAULT 0,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS journals (
    key              TEXT PRIMARY KEY,
    site             TEXT NOT NULL,
    kind             TEXT NOT NULL,
    famly_invoice_id TEXT,
    month            TEXT NOT NULL,
    amount_cents     INTEGER NOT NULL,
    xero_journal_id  TEXT,
    status           TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoice_decisions (
    famly_invoice_id TEXT PRIMARY KEY,
    site             TEXT NOT NULL,
    invoice_no       TEXT,
    fingerprint      TEXT NOT NULL,
    nonce            TEXT NOT NULL,
    decision         TEXT,
    decided_by       TEXT,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_marks (
    site        TEXT PRIMARY KEY,
    event_rowid INTEGER NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reconcile_flags (
    key        TEXT PRIMARY KEY,
    site       TEXT NOT NULL,
    first_seen TEXT NOT NULL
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
        have = {r[1] for r in conn.execute("PRAGMA table_info(invoices)")}
        # Drew 2026-12-11: which payer an invoice is for and Xero's own number (HubSpot's Xero app keeps only that
        # reliably), so hubspot-invoice-link can find the HubSpot contact.
        for column in ("bill_payer_id", "xero_invoice_number"):
            if column not in have:
                try:
                    conn.execute(f"ALTER TABLE invoices ADD COLUMN {column} TEXT")
                except sqlite3.OperationalError as exc:      # another process added it first
                    if "duplicate column" not in str(exc):
                        raise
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


def contact_for(bill_payer_id: str, path: Path | None = None) -> str:
    """The Xero contact id a Famly bill payer's invoices go to: its own linked row, else its primary's (shared)."""
    own = get(bill_payer_id, path)
    if own and own.get("status") == LINKED and own.get("xero_contact_id"):
        return own["xero_contact_id"]
    primary = shared_primary(bill_payer_id, path)
    row = get(primary, path) if primary else None
    return row["xero_contact_id"] if row and row.get("status") == LINKED and row.get("xero_contact_id") else ""


# ---- invoices and journals (step 3): ids, numbers and amounts in pence only ----
INV_PENDING, INV_PUSHED, INV_VOIDED, INV_SKIPPED, INV_HELD = "pending", "pushed", "voided", "skipped", "held"
J_PENDING, J_POSTED, J_VOIDED, J_FLAGGED, J_HELD = "pending", "posted", "voided", "flagged", "held"


def get_invoice(famly_invoice_id: str, path: Path | None = None) -> dict | None:
    with connect(path) as conn:
        row = conn.execute("SELECT * FROM invoices WHERE famly_invoice_id = ?", (famly_invoice_id,)).fetchone()
    return dict(row) if row else None


def set_invoice(famly_invoice_id: str, site: str, status: str, path: Path | None = None, **fields) -> bool:
    """Insert or update one invoice row. True when status or note changed (= worth a Slack line)."""
    allowed = {"invoice_no", "xero_invoice_id", "note", "total_cents", "fee_month", "fee_7100_cents", "bill_payer_id",
               "xero_invoice_number"}
    if set(fields) - allowed:
        raise ValueError("unknown invoice field")
    with connect(path) as conn:
        old = conn.execute("SELECT status, note FROM invoices WHERE famly_invoice_id = ?",
                           (famly_invoice_id,)).fetchone()
        changed = not old or old["status"] != status or ("note" in fields and old["note"] != fields["note"])
        if old:
            sets = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(f"UPDATE invoices SET status = ?, updated_at = ?{', ' + sets if sets else ''} "
                         "WHERE famly_invoice_id = ?", (status, _now(), *fields.values(), famly_invoice_id))
        else:
            cols = ", ".join(("famly_invoice_id", "site", "status", "updated_at", *fields))
            marks = ", ".join("?" for _ in range(4 + len(fields)))
            conn.execute(f"INSERT INTO invoices ({cols}) VALUES ({marks})",
                         (famly_invoice_id, site, status, _now(), *fields.values()))
    return changed


def note_invoice_payer(famly_invoice_id: str, bill_payer_id: str, path: Path | None = None) -> None:
    """Fill in the bill payer of a row that has none (a held invoice is stored without one)."""
    with connect(path) as conn:
        conn.execute("UPDATE invoices SET bill_payer_id = ? WHERE famly_invoice_id = ? AND bill_payer_id IS NULL",
                     (bill_payer_id, famly_invoice_id))


def unfinished_invoice_payers(site: str, path: Path | None = None) -> set[str]:
    """Bill payers of this site's held or pending invoices, or pushed ones with a note (changed, void refused).
    "" is in the set when such an invoice has no bill payer stored."""
    with connect(path) as conn:
        rows = conn.execute("SELECT DISTINCT bill_payer_id FROM invoices WHERE site = ? AND (status IN (?, ?) OR "
                            "(status = ? AND note IS NOT NULL))",
                            (site, INV_PENDING, INV_HELD, INV_PUSHED)).fetchall()
    return {r["bill_payer_id"] or "" for r in rows}


def shared_rows(path: Path | None = None) -> list[dict]:
    with connect(path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM shared_codes")]


def pushed_invoices(path: Path | None = None) -> list[dict]:
    """Every pushed invoice: famly id, site, Xero id and number, bill payer id, total (ids and numbers only)."""
    with connect(path) as conn:
        rows = conn.execute("SELECT famly_invoice_id, site, xero_invoice_id, xero_invoice_number, bill_payer_id, "
                            "total_cents FROM invoices WHERE status = ?", (INV_PUSHED,)).fetchall()
    return [dict(r) for r in rows]


def get_journal(key: str, path: Path | None = None) -> dict | None:
    with connect(path) as conn:
        row = conn.execute("SELECT * FROM journals WHERE key = ?", (key,)).fetchone()
    return dict(row) if row else None


def set_journal(key: str, site: str, kind: str, month: str, amount_cents: int, status: str,
                path: Path | None = None, famly_invoice_id: str | None = None, xero_journal_id: str | None = None) -> None:
    with connect(path) as conn:
        conn.execute("INSERT INTO journals (key, site, kind, famly_invoice_id, month, amount_cents, xero_journal_id, "
                     "status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                     "status = excluded.status, updated_at = excluded.updated_at, "
                     "xero_journal_id = COALESCE(excluded.xero_journal_id, journals.xero_journal_id)",
                     (key, site, kind, famly_invoice_id, month, amount_cents, xero_journal_id, status, _now()))


def invoice_journals(famly_invoice_id: str, path: Path | None = None) -> list[dict]:
    with connect(path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM journals WHERE famly_invoice_id = ? ORDER BY month",
                                              (famly_invoice_id,))]


def fees_7100(site: str, month: str, path: Path | None = None) -> int:
    """Pence of 7100 fees for `month` on invoices pushed (not voided) to Xero."""
    with connect(path) as conn:
        return conn.execute("SELECT COALESCE(SUM(fee_7100_cents), 0) FROM invoices WHERE site = ? AND fee_month = ? "
                            "AND status = ?", (site, month, INV_PUSHED)).fetchone()[0]


def released_7100(site: str, month: str, path: Path | None = None) -> int:
    """Pence of `month`'s 7100 fees moved to 1000 by POSTED release journals, minus drops flagged for the
    accountant (an invoice voided after its release), so later additions are still released."""
    with connect(path) as conn:
        posted = conn.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM journals WHERE site = ? AND kind = '7100' "
                              "AND month = ? AND status = ?", (site, month, J_POSTED)).fetchone()[0]
        dropped = conn.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM journals WHERE site = ? AND "
                               "kind = '7100-drop' AND month = ?", (site, month)).fetchone()[0]
    return posted - dropped


def count_7100(site: str, month: str, path: Path | None = None) -> int:
    with connect(path) as conn:
        return conn.execute("SELECT COUNT(*) FROM journals WHERE site = ? AND kind = '7100' AND month = ?",
                            (site, month)).fetchone()[0]


def count_drops(site: str, month: str, path: Path | None = None) -> int:
    with connect(path) as conn:
        return conn.execute("SELECT COUNT(*) FROM journals WHERE site = ? AND kind = '7100-drop' AND month = ?",
                            (site, month)).fetchone()[0]


def journals_7100(site: str, month: str, statuses: tuple, path: Path | None = None) -> list[dict]:
    marks = ", ".join("?" for _ in statuses)
    with connect(path) as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM journals WHERE site = ? AND kind = '7100' AND month = ? "
                                              f"AND status IN ({marks}) ORDER BY key", (site, month, *statuses))]


def months_7100(site: str, path: Path | None = None) -> list[str]:
    with connect(path) as conn:
        return [r[0] for r in conn.execute("SELECT DISTINCT fee_month FROM invoices WHERE site = ? AND "
                                           "fee_month IS NOT NULL ORDER BY fee_month", (site,))]


# ---- Slack decisions on an invoice's adjustment lines (Drew 2026-12-10): ids, codes and a Slack user id only ----
def decision_for(famly_invoice_id: str, fingerprint: str, path: Path | None = None) -> str | None:
    """Drew's decision, only if it was made on this same invoice content (fingerprint)."""
    with connect(path) as conn:
        row = conn.execute("SELECT decision FROM invoice_decisions WHERE famly_invoice_id = ? AND fingerprint = ?",
                           (famly_invoice_id, fingerprint)).fetchone()
    return row["decision"] if row else None


def ask_decision(famly_invoice_id: str, site: str, invoice_no: str, fingerprint: str, path: Path | None = None,
                 reset: bool = False) -> str | None:
    """The nonce of a NEW question to post, or None when this question is already open (asked once only). A row
    for other content (the invoice changed in Famly), or `reset` (the decision did not fit), is asked again."""
    import secrets
    with connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT fingerprint, decision FROM invoice_decisions WHERE famly_invoice_id = ?",
                               (famly_invoice_id,)).fetchone()
            if row and row["fingerprint"] == fingerprint and not reset:
                conn.execute("COMMIT")
                return None
            nonce = secrets.token_hex(8)
            conn.execute("INSERT INTO invoice_decisions (famly_invoice_id, site, invoice_no, fingerprint, nonce, "
                         "decision, decided_by, updated_at) VALUES (?, ?, ?, ?, ?, NULL, NULL, ?) "
                         "ON CONFLICT(famly_invoice_id) DO UPDATE SET fingerprint = excluded.fingerprint, "
                         "nonce = excluded.nonce, decision = NULL, decided_by = NULL, updated_at = excluded.updated_at",
                         (famly_invoice_id, site, invoice_no, fingerprint, nonce, _now()))
            conn.execute("COMMIT")
            return nonce
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def drop_question(famly_invoice_id: str, path: Path | None = None) -> None:
    """Forget an open question whose Slack post failed (only while unanswered), so the next run asks again."""
    with connect(path) as conn:
        conn.execute("DELETE FROM invoice_decisions WHERE famly_invoice_id = ? AND decision IS NULL", (famly_invoice_id,))


def delete_decision(famly_invoice_id: str, path: Path | None = None) -> None:
    """Forget a question and any answer (the invoice was cancelled in Famly before it reached Xero)."""
    with connect(path) as conn:
        conn.execute("DELETE FROM invoice_decisions WHERE famly_invoice_id = ?", (famly_invoice_id,))


D_OK, D_HANDLED, D_STALE, D_UNKNOWN = "ok", "handled", "stale", "unknown"


def decide(famly_invoice_id: str, nonce: str, decision: str, user: str | None, path: Path | None = None) -> str:
    """Record a click once: only on the open question with this nonce (an old message or a second click does
    nothing)."""
    with connect(path) as conn:
        row = conn.execute("SELECT nonce, decision FROM invoice_decisions WHERE famly_invoice_id = ?",
                           (famly_invoice_id,)).fetchone()
        if not row:
            return D_UNKNOWN
        if not nonce or row["nonce"] != nonce:
            return D_STALE
        cur = conn.execute("UPDATE invoice_decisions SET decision = ?, decided_by = ?, updated_at = ? "
                           "WHERE famly_invoice_id = ? AND nonce = ? AND decision IS NULL",
                           (decision, user, _now(), famly_invoice_id, nonce))
    return D_OK if cur.rowcount == 1 else D_HANDLED


# ---- xero-sync-run (auto.py): the newest Famly webhook handled per site, and reconcile flags posted once ----
def get_mark(site: str, path: Path | None = None) -> int:
    """The famly_events rowid of the newest webhook already handled for this site (0 = none)."""
    with connect(path) as conn:
        row = conn.execute("SELECT event_rowid FROM sync_marks WHERE site = ?", (site,)).fetchone()
    return row["event_rowid"] if row else 0


def set_mark(site: str, event_rowid: int, path: Path | None = None) -> None:
    """Move the site's mark forward only (never back)."""
    with connect(path) as conn:
        conn.execute("INSERT INTO sync_marks (site, event_rowid, updated_at) VALUES (?, ?, ?) ON CONFLICT(site) DO "
                     "UPDATE SET event_rowid = MAX(sync_marks.event_rowid, excluded.event_rowid), "
                     "updated_at = excluded.updated_at", (site, event_rowid, _now()))


def new_flag(key: str, site: str, path: Path | None = None) -> bool:
    """True the first time this flag is seen (= post it); False after."""
    with connect(path) as conn:
        cur = conn.execute("INSERT OR IGNORE INTO reconcile_flags (key, site, first_seen) VALUES (?, ?, ?)",
                           (key, site, _now()))
    return cur.rowcount == 1


def clear_flags(site: str, prefix: str, keep: set, path: Path | None = None) -> None:
    """Forget this site's flags with `prefix` that are no longer true, so they are posted again if they return."""
    with connect(path) as conn:
        for row in conn.execute("SELECT key FROM reconcile_flags WHERE site = ? AND key LIKE ?",
                                (site, prefix + "%")).fetchall():
            if row["key"] not in keep:
                conn.execute("DELETE FROM reconcile_flags WHERE key = ?", (row["key"],))
