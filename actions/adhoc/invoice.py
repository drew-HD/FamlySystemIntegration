"""The ad hoc invoice (Drew, 2026-12-02): after a VERIFIED booking, send the invoice for it the same way as the
deposit invoice, then move the deal to Invoice Sent. ADHOC_INVOICE=on with ADHOC_MODE live; the plan approval covers
it (no second approval).

  1. the child's ONE bill payer is read (`deposit.reads.the_bill_payer`; missing or ambiguous: no invoice);
  2. a PREVIEW (Famly saves nothing) for invoice date today, due in DEPOSIT_INVOICE_DUE_DAYS (7), period = the
     Sunday after the LAST booked ad hoc session (from = to; Drew 2026-12-02: the probe showed a period on the
     Sunday after today does not carry a later booking);
  3. sent only when the preview is ONE invoice whose total is EXACTLY the approved `totalAfterDiscount`;
  4. the job's invoice_state is set to "sending" BEFORE the Persist request (atomic): an unclear outcome is
     `invoice_outcome_unknown` and is never sent again; a clear success records the invoice id ("sent");
  5. then the deal moves to Invoice Sent in HubSpot (one PATCH, never retried; a failure is a problem code).

Every gap is a code; nothing is guessed. Ids and codes only in logs.
"""

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from actions.deposit import config as deposit_config
from actions.deposit import famly as deposit_famly
from actions.deposit import reads as deposit_reads
from actions.deposit.writes import following_sunday

from . import store

logger = logging.getLogger(__name__)

SENT = "invoice_sent"
ZERO = "invoice_nothing_to_pay"                 # 100% discount: nothing to invoice (not a problem)
UNVERIFIED = "invoice_skipped_booking_unverified"
PREVIEW_FAILED = "invoice_preview_failed"
MISMATCH = "invoice_preview_mismatch"
UNKNOWN = "invoice_outcome_unknown"
ALREADY = "invoice_already_sent"
SENT_TOTAL_DIFFERS = "invoice_sent_total_differs"   # sent, but Famly's saved total is not the approved one
TOTAL_INVALID = "invoice_total_invalid"
PERIOD_INVALID = "invoice_period_invalid"       # no booking dates to place the period on
PAYER_CODES = {"bill_payer_missing", "bill_payer_ambiguous", "bill_payer_scan_failed"}   # prefixed with invoice_
PROBLEMS = {UNVERIFIED, PREVIEW_FAILED, MISMATCH, UNKNOWN, TOTAL_INVALID, PERIOD_INVALID, SENT_TOTAL_DIFFERS, *(f"invoice_{c}" for c in PAYER_CODES)}


def invoice_day(plan: dict) -> date | None:
    """The Sunday after the last booked session (a Sunday session gives the next Sunday); None without dates."""
    try:
        last = max(date.fromisoformat(str(b["date"])[:10]) for b in plan["bookings"])
    except (KeyError, TypeError, ValueError):            # no bookings (max of nothing) or a bad date
        return None
    return following_sunday(last)


@dataclass
class Result:
    code: str
    invoice_id: str | None = None
    total: str | None = None


class InvoiceWriter:
    """The ONLY path that persists an ad hoc invoice (internal GraphQL CreateInvoice, mode Persist, notify on)."""

    def __init__(self, gql):
        self.gql = gql

    def persist(self, bill_payer_id: str, invoice_date: str, due_date: str, day: str) -> list[dict]:
        body = self.gql.execute(query_path=deposit_famly.INVOICE_QUERY, operation_name=deposit_famly.INVOICE_OP,
                                variables=deposit_famly.invoice_variables(bill_payer_id, invoice_date, due_date, day,
                                                                          day, deposit_famly.MODE_PERSIST, True))
        return deposit_famly.invoice_results(body)


def send(job: store.Job, *, gql, public, writer: InvoiceWriter, plan: dict, child_id: str, today: date) -> Result:
    """Preview, then send the invoice for this job's booking. Never raises."""
    current = store.get(job.id)
    if current is not None and current.invoice_state is not None:          # never a second invoice for one job
        return Result(ALREADY if current.invoice_state == "sent" else UNKNOWN, current.invoice_id)
    try:
        expected = Decimal(str(plan["totalAfterDiscount"]))
    except (KeyError, InvalidOperation):
        return Result(TOTAL_INVALID)
    if expected <= 0:
        return Result(ZERO)
    sunday = invoice_day(plan)
    if sunday is None:
        return Result(PERIOD_INVALID)
    payer_id, code = deposit_reads.the_bill_payer(public, plan["siteId"], child_id)
    if code:
        return Result(f"invoice_{code}")
    invoice_date = today.isoformat()
    due = (today + timedelta(days=deposit_config.invoice_due_days())).isoformat()
    day = sunday.isoformat()
    try:
        preview = deposit_famly.preview_invoice(gql, payer_id, invoice_date, due, day, day)
    except Exception as exc:  # noqa: BLE001 - a preview saves nothing
        logger.warning("adhoc invoice: preview failed job=%s (%s)", job.id, type(exc).__name__)
        return Result(PREVIEW_FAILED)
    try:
        total = Decimal(str(preview[0]["total"])) if len(preview) == 1 and preview[0]["ok"] else None
    except (InvalidOperation, KeyError, TypeError):
        total = None
    if total != expected:
        logger.warning("adhoc invoice: preview does not match job=%s", job.id)
        return Result(MISMATCH, total=None if total is None else f"{total:.2f}")
    if not store.mark_invoice_sending(job.id):                               # persisted BEFORE the request
        return Result(UNKNOWN)
    try:
        result = writer.persist(payer_id, invoice_date, due, day)
    except Exception as exc:  # noqa: BLE001 - outcome unknown: never sent again
        logger.error("adhoc invoice: persist failed job=%s (%s)", job.id, type(exc).__name__)
        return Result(UNKNOWN)
    if len(result) != 1 or not result[0]["ok"]:
        return Result(UNKNOWN)
    invoice_id = str(result[0].get("invoiceId") or "")
    if not invoice_id:
        return Result(UNKNOWN)                     # stays "sending": a person checks, never resent
    store.mark_invoice_sent(job.id, invoice_id)
    try:
        saved = Decimal(str(result[0].get("total")))
    except (InvalidOperation, TypeError):
        saved = None
    if saved != expected:                          # something was added between the preview and the send
        logger.warning("adhoc invoice: sent total differs job=%s", job.id)
        return Result(SENT_TOTAL_DIFFERS, invoice_id, None if saved is None else f"{saved:.2f}")
    logger.info("adhoc invoice sent job=%s child=%s", job.id, child_id)
    return Result(SENT, invoice_id, f"{expected:.2f}")
