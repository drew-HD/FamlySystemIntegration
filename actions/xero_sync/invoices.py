"""Step 3 of the Famly -> Xero sync: Famly invoices -> Xero sales invoices, plus the fee journals.

Rules (Drew 2026-12-09/10; docs/pipelines/xero-sync.md):
  * Invoices dated from CUTOVER (2026-12-01). Famly status 1 = open (pushed), 2 = cancelled (voided in Xero if it
    was pushed), 3 = Famly's credit note (never pushed). Any other status = held.
  * An invoice whose adjustment (CUSTOM / CREDIT) lines all say Xero / Bright Horizons, or whose note says it was
    paid in advance through Xero, is SKIPPED. Other adjustment lines are applied to the fees and/or ad hoc by
    Drew's rules (2026-12-10, `_place`), or asked in Slack when the title is cut off or says paid / payment.
    An unknown line type, a child with no URN, fee dates that do not parse, a total that does not add up, or a bill
    payer with no linked Xero contact = HELD (Slack), never guessed.
  * One Xero line per child URN and account: PURCHASE -> 1010, DEPOSIT -> 7000, PLAN (fees): all in the invoice's
    month (or earlier) -> 1000; all in ONE later month -> 7100; covering more than one month -> 7102 (Parent
    Advanced Fee Payment).
  * 7102: one manual journal per covered month, dated the 1st, Dr 7102 / Cr 1000, the month's share by days
    (inclusive Famly from/to), rounding on the last month of each line. Created with the invoice.
  * 7100: one journal per site per month, dated the 1st, Dr 7100 / Cr 1000, made by the run on or after the 1st;
    a later addition gets a top-up journal. A drop (an invoice voided after its release) is flagged, not reversed.
  * Every Xero write is stored pending FIRST; a pending invoice or journal is looked up by its Reference /
    Narration before anything is resent, so a lost reply never duplicates. Ids, numbers and pence only are
    stored; names never.
"""

import csv
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

from core import xero
from . import store

logger = logging.getLogger(__name__)

CUTOVER = date(2026, 12, 1)
ADHOC, DEPOSIT, FEES, FEES_NEXT, FEES_ADVANCE = "1010", "7000", "1000", "7100", "7102"
LINE_ACCOUNT = {"PURCHASE": ADHOC, "DEPOSIT": DEPOSIT}
LABEL = {ADHOC: "Ad hoc sessions", DEPOSIT: "Deposit", FEES: "Nursery fees", FEES_NEXT: "Nursery fees (next month)",
         FEES_ADVANCE: "Nursery fees paid in advance"}
CREDIT_SKIP = re.compile(r"xero|bright\s*horizons", re.I)
ADJUST_TYPES = ("CUSTOM", "CREDIT")
# Famly's note on an invoice that only clears fees already paid in advance in Xero (e.g. City 636; Drew 2026-12-10)
NOTE_PAID_IN_XERO = re.compile(r"paid\s+in\s+advance\s+through\s+xero", re.I)
# An adjustment line Drew decides in Slack: title cut off by Famly, or it says paid / payment (Drew 2026-12-10)
ASK_TITLE = re.compile(r"…|\.\.\.\s*$|\bpaid\b|\bpayments?\b", re.I)
MONTH_NAMES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
ADHOC_TITLE = re.compile(r"ad[\s-]*hoc|bright\s*horizons|\bbh\b", re.I)
# Slack decisions for an invoice's adjustment lines (store.invoice_decisions)
D_PLAN, D_ADHOC, D_SPLIT, D_LEAVE_OUT, D_SKIP = "plan", "adhoc", "split", "leave_out_adhoc", "skip"
DECISIONS = (D_PLAN, D_ADHOC, D_SPLIT, D_LEAVE_OUT, D_SKIP)

# outcomes
PUSHED, WOULD_PUSH, ALREADY, VOIDED, WOULD_VOID, SKIPPED, HELD = (
    "pushed", "would_push", "already_pushed", "voided", "would_void", "skipped", "held")

HOLD_TEXT = {
    "unknown_status": "its Famly status is not open, cancelled or a credit note",
    "credit_line_other": "it has a CREDIT line that is not ad hoc paid in Xero / Bright Horizons",
    "unknown_line_type": "it has a line of an unknown type",
    "child_urn_missing": "a child on it has no URN",
    "fee_dates": "a fee line has missing or impossible dates",
    "amount": "an amount is not a whole number of pence",
    "total_mismatch": "its lines do not add up to the invoice total",
    "negative_total": "its total is negative",
    "no_xero_contact": "its bill payer has no linked Xero contact",
    "xero_rejected": "Xero rejected the invoice",
    "contact_archived": "its Xero contact is archived and Xero refused to unarchive it: unarchive it by hand",
    "duplicate_in_xero": "more than one Xero invoice has its reference",
    "changed_after_push": "it changed in Famly after it was pushed to Xero (not updated; check it)",
    "void_rejected": "it was cancelled in Famly but Xero refused to void it (paid?)",
    "journal_rejected": "Xero rejected one of its advance-fee journals",
    "adjustment_decision": "an adjustment line needs your decision in Slack",
    "adjustment_no_target": "an adjustment line has no plan or ad hoc line to apply to",
    "decision_impossible": "the Slack decision does not fit its lines (asked again)",
    "negative_line": "an adjustment takes a fee or ad hoc line below zero",
}


class Hold(Exception):
    def __init__(self, note: str):
        super().__init__(note)
        self.note = note


def pence(value) -> int:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise Hold("amount") from None
    if d * 100 != (d * 100).to_integral_value():
        raise Hold("amount")
    return int(d * 100)


def _date(value) -> date:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        raise Hold("fee_dates") from None


def _month(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def split_by_days(cents: int, start: date, end: date) -> dict[str, int]:
    """{month: pence} for an inclusive range, by days; the last month takes the rounding so it adds up exactly."""
    if end < start:
        raise Hold("fee_dates")
    days: dict[str, int] = {}
    d = start
    while d <= end:
        days[_month(d)] = days.get(_month(d), 0) + 1
        d += timedelta(days=1)
    total, out, months = sum(days.values()), {}, sorted(days)
    for m in months[:-1]:
        out[m] = cents * days[m] // total if cents >= 0 else -((-cents) * days[m] // total)
    out[months[-1]] = cents - sum(out.values())
    return out


def spread(cents: int, weights: list[int]) -> list[int]:
    """`cents` shared pro rata to `weights` (each truncated toward zero, the last takes the rounding)."""
    total = sum(weights)
    if not weights or total <= 0 or any(w < 0 for w in weights):
        raise Hold("adjustment_no_target")
    out = [(abs(cents) * w // total) * (1 if cents >= 0 else -1) for w in weights[:-1]]
    return out + [cents - sum(out)]


def even_months(cents: int, months: list[str]) -> dict[str, int]:
    """`cents` spread evenly over `months` (sorted), the last month takes the rounding."""
    each =(abs(cents) // len(months)) * (1 if cents >= 0 else -1)
    out = {m: each for m in months[:-1]}
    out[months[-1]] = cents - sum(out.values())
    return out


def fingerprint(inv: dict) -> str:
    """What a Slack decision was made on: the total, the note and every line (type, amount, title, child, dates). A change in
    Famly makes an old decision stale (asked again)."""
    import hashlib
    import json
    lines = sorted((str(ln.get("type")), str(ln.get("amount")), str(ln.get("title")), str(ln.get("childId")),
                    str(ln.get("from")), str(ln.get("to"))) for ln in inv.get("lines") or [] if isinstance(ln, dict))
    return hashlib.sha256(json.dumps([str(inv.get("amount")), str(inv.get("note")), lines]).encode()).hexdigest()[:16]


@dataclass
class Plan:
    famly_id: str
    invoice_no: str
    bill_payer_id: str
    date: date
    due: date
    total: int = 0
    lines: dict = field(default_factory=dict)        # (urn, account) -> pence
    advance: dict = field(default_factory=dict)      # month -> pence (7102 journals)
    fee_month: str | None = None                     # 7100 month
    fee_7100: int = 0
    cancelled: bool = False
    skip: str = ""
    fee_months: list = field(default_factory=list)   # the months the fee lines cover (YYYY-MM), for the line text

    @property
    def reference(self) -> str:
        return f"Famly {self.invoice_no}"

    def describe(self, account: str, urn: str) -> str:
        """The Xero line text. Nursery fee lines show the month(s) they cover (Drew 2026-12-11): "Nursery Fees (Jan)
        HD0001CL", or "Nursery Fees (Jan–Mar) HD0001CL" when paid in advance. Other lines keep their label."""
        if account in (FEES, FEES_NEXT, FEES_ADVANCE) and self.fee_months:
            names = [MONTH_NAMES[int(m[5:7]) - 1] for m in (self.fee_months[0], self.fee_months[-1])]
            span = names[0] if len(self.fee_months) == 1 else f"{names[0]}\u2013{names[1]}"
            return f"Nursery Fees ({span}) {urn}"
        return f"{LABEL[account]} {urn}"

    def xero_invoice(self, contact_id: str) -> dict:
        lines = [{"Description": self.describe(acct, urn), "Quantity": 1, "UnitAmount": cents / 100,
                  "AccountCode": acct, "TaxType": "NONE"}
                 for (urn, acct), cents in sorted(self.lines.items())]
        return {"Type": "ACCREC", "Contact": {"ContactID": contact_id}, "Date": self.date.isoformat(),
                "DueDate": self.due.isoformat(), "Reference": self.reference, "Status": "AUTHORISED",
                "LineAmountTypes": "NoTax", "LineItems": lines}


def build(inv: dict, urns: dict, decision: str | None = None) -> Plan:
    """The Xero view of one Famly invoice. Raises Hold for anything that could misprice it. `decision`: Drew's Slack
    choice for its adjustment (CUSTOM / CREDIT) lines, if any (only ever one made on this same invoice content)."""
    plan = Plan(str(inv.get("id") or ""), str(inv.get("invoiceNo") or ""), str(inv.get("billPayerId") or ""),
                _date(inv.get("date")), _date(inv.get("due") or inv.get("date")))
    if not plan.famly_id or not plan.invoice_no:
        raise Hold("unknown_status")
    status = inv.get("status")
    if status == 3:
        plan.skip = "famly_credit_note"
        return plan
    if status == 2:
        plan.cancelled = True
        return plan
    if status != 1:
        raise Hold("unknown_status")
    if plan.date < CUTOVER:
        plan.skip = "before_cutover"
        return plan
    if NOTE_PAID_IN_XERO.search(str(inv.get("note") or "")):
        plan.skip = "paid_in_advance_in_xero"
        return plan
    lines = [ln for ln in inv.get("lines") or [] if isinstance(ln, dict)]
    adjust = [ln for ln in lines if ln.get("type") in ADJUST_TYPES]
    if adjust and all(CREDIT_SKIP.search(str(ln.get("title") or "")) for ln in adjust):
        plan.skip = "credit_line_paid_elsewhere"
        return plan
    if adjust and decision == D_SKIP:
        plan.skip = "decided_skip"
        return plan
    fee_lines, purchases = [], []   # [urn, pence, from, to] / [urn, pence]
    for ln in lines:
        kind = ln.get("type")
        if kind in ADJUST_TYPES:
            continue
        cents = pence(ln.get("amount"))
        urn = str(urns.get(ln.get("childId")) or "").strip().upper()
        if not urn:
            raise Hold("child_urn_missing")
        if kind == "PURCHASE":
            purchases.append([urn, cents])
        elif kind == "DEPOSIT":
            plan.lines[(urn, DEPOSIT)] = plan.lines.get((urn, DEPOSIT), 0) + cents
        elif kind == "PLAN":
            fee_lines.append([urn, cents, _date(ln.get("from")), _date(ln.get("to"))])
        else:
            raise Hold("unknown_line_type")
    left_out, fee_adjusted = 0, False
    if adjust:
        if decision is None and any(ASK_TITLE.search(str(ln.get("title") or "")) for ln in adjust):
            raise Hold("adjustment_decision")
        if decision == D_LEAVE_OUT:
            if not purchases:
                raise Hold("decision_impossible")
            left_out = sum(c for _, c in purchases) + sum(pence(ln.get("amount")) for ln in adjust)
            purchases = []
        else:
            to_fees, to_adhoc = _place(adjust, fee_lines, purchases, decision)
            for amount, rows in ((to_fees, fee_lines), (to_adhoc, purchases)):
                if amount:
                    for row, share in zip(rows, spread(amount, [r[1] for r in rows])):
                        row[1] += share
            fee_adjusted = bool(to_fees)
            if any(r[1] < 0 for r in fee_lines + purchases):
                raise Hold("negative_line")
    for urn, cents in purchases:
        plan.lines[(urn, ADHOC)] = plan.lines.get((urn, ADHOC), 0) + cents
    if fee_lines:
        splits = [(urn, cents, split_by_days(cents, start, end)) for urn, cents, start, end in fee_lines]
        months = sorted({m for _, _, s in splits for m in s})
        plan.fee_months = months
        inv_month = _month(plan.date)
        if len(months) > 1:
            account = FEES_ADVANCE
            if fee_adjusted:  # an adjusted advance (e.g. annualised fees): even months (Drew 2026-12-10, CW 634)
                plan.advance = even_months(sum(c for _, c, _ in splits), months)
            else:
                for _, _, s in splits:
                    for m, c in s.items():
                        plan.advance[m] = plan.advance.get(m, 0) + c
        elif months[0] > inv_month:
            account, plan.fee_month = FEES_NEXT, months[0]
        else:
            account = FEES
        for urn, cents, _ in splits:
            plan.lines[(urn, account)] = plan.lines.get((urn, account), 0) + cents
        if account == FEES_NEXT:
            plan.fee_7100 = sum(c for _, c, _ in splits)
    plan.total = sum(plan.lines.values())
    if plan.total != pence(inv.get("amount")) - left_out:
        raise Hold("total_mismatch")
    if plan.total < 0:
        raise Hold("negative_total")
    if plan.total == 0:
        plan.skip = "zero_total"
    return plan


def _place(adjust: list[dict], fee_lines: list, purchases: list, decision: str | None) -> tuple[int, int]:
    """(pence to the fee lines, pence to the ad hoc lines) for the adjustment lines (Drew 2026-12-10): only fees
    or only ad hoc on the invoice -> those; a title saying ad hoc / Bright Horizons / BH -> ad hoc; the rest -> ad
    hoc if they cancel the ad hoc total exactly, fees if they cancel the fee total exactly, else split pro rata."""
    fees, adhoc = sum(r[1] for r in fee_lines), sum(r[1] for r in purchases)
    amounts = [(pence(ln.get("amount")), str(ln.get("title") or "")) for ln in adjust]
    total = sum(a for a, _ in amounts)
    if decision in (D_PLAN, D_ADHOC, D_SPLIT):
        if (decision == D_PLAN and not fee_lines) or (decision == D_ADHOC and not purchases) \
                or (decision == D_SPLIT and not (fee_lines and purchases)):
            raise Hold("decision_impossible")
        if decision == D_PLAN:
            return total, 0
        if decision == D_ADHOC:
            return 0, total
        part = spread(total, [fees, adhoc])
        return part[0], part[1]
    if not fee_lines and not purchases:
        raise Hold("adjustment_no_target")
    if not purchases:
        return total, 0
    if not fee_lines:
        return 0, total
    to_adhoc = sum(a for a, t in amounts if ADHOC_TITLE.search(t))
    rest = total - to_adhoc
    if rest and -rest == adhoc:
        return 0, total
    if rest and -rest == fees:
        return rest, to_adhoc
    if not rest:
        return 0, to_adhoc
    part = spread(rest, [fees, adhoc])
    return part[0], to_adhoc + part[1]


def advance_journal(plan: Plan, month: str, cents: int) -> dict:
    return {"Narration": f"Famly {plan.invoice_no} advance fees {month}", "Date": f"{month}-01", "Status": "POSTED",
            "LineAmountTypes": "NoTax",
            "JournalLines": [{"AccountCode": FEES_ADVANCE, "LineAmount": cents / 100, "Description": plan.reference},
                             {"AccountCode": FEES, "LineAmount": -cents / 100, "Description": plan.reference}]}


def release_journal(month: str, n: int, cents: int) -> dict:
    return {"Narration": f"Famly fees invoiced in advance {month} release {n}", "Date": f"{month}-01",
            "Status": "POSTED", "LineAmountTypes": "NoTax",
            "JournalLines": [{"AccountCode": FEES_NEXT, "LineAmount": cents / 100},
                             {"AccountCode": FEES, "LineAmount": -cents / 100}]}


@dataclass
class Row:
    famly_invoice_id: str
    invoice_no: str
    site: str
    outcome: str
    total_cents: int = 0
    xero_invoice_id: str = ""
    note: str = ""


class SiteRun:
    def __init__(self, site: str, client, live: bool, post: Callable[[str], None], today: date,
                 store_path: Path | None = None, ask: Callable[[str, str], object] | None = None):
        self.site, self.client, self.live, self.post, self.today = site, client, live, post, today
        self.ask = ask  # (text, button value) -> the Slack question with the decision buttons
        self.store_path = store_path
        self.new_holds: list[str] = []
        self.flags: list[str] = []
        self.journal_rows: list[str] = []  # dry-run / live journal lines for the summary
        self.rejections: list[tuple] = []  # (invoice no / narration, Xero's messages): terminal only, never logged
        self.rows: list[Row] = []
        self.dry_7100: dict[str, int] = {}  # month -> pence a dry run would push to 7100
        self.archived_ids: set | None = None  # archived Xero contacts, read at the first push

    # -- holds and flags (ids and numbers only: no names reach Slack from here) --
    def hold(self, famly_id: str, invoice_no: str, note: str, total: int = 0) -> Row:
        """Held: nothing written. A row that is pending or pushed (it may already be in Xero) KEEPS that status,
        with the note, so the next run still looks it up by Reference / still manages it."""
        saved = store.get_invoice(famly_id, self.store_path) if famly_id else None
        keep = saved["status"] if saved and saved["status"] in (store.INV_PENDING, store.INV_PUSHED) else None
        if self.live and store.set_invoice(famly_id, self.site, keep or store.INV_HELD, self.store_path,
                                           invoice_no=invoice_no, note=note):
            self.new_holds.append(f"Famly invoice {invoice_no or famly_id}: {HOLD_TEXT[note]}")
        logger.info("xero invoices: famly invoice %s held (%s)", famly_id, note)
        return Row(famly_id, invoice_no, self.site, HELD, total, "", note)

    def flag(self, text: str) -> None:
        self.flags.append(text)

    def _ask(self, inv: dict, famly_id: str, no: str, fp: str, retry: bool) -> None:
        """One Slack question per invoice content (live runs only); the click is stored, the next run applies it."""
        if not self.live or self.ask is None:
            return
        nonce = store.ask_decision(famly_id, self.site, no, fp, self.store_path, reset=retry)
        if nonce and not self.ask(decision_text(self.site, inv, retry), f"{famly_id}:{nonce}"):
            store.drop_question(famly_id, self.store_path)  # the post failed: ask again next run

    # -- one Famly invoice --
    def one(self, inv: dict, urns: dict) -> Row:
        famly_id, no = str(inv.get("id") or ""), str(inv.get("invoiceNo") or "")
        saved = store.get_invoice(famly_id, self.store_path) if famly_id else None
        fp = fingerprint(inv)
        decision = store.decision_for(famly_id, fp, self.store_path) if famly_id else None
        try:
            plan = build(inv, urns, decision)
        except Hold as h:
            if saved and saved["status"] == store.INV_PUSHED:  # already in Xero: never re-held, only flagged
                return self._changed(saved, famly_id, no)
            retry = decision is not None and h.note in ("decision_impossible", "negative_line", "adjustment_no_target")
            if famly_id and (h.note == "adjustment_decision" or retry):
                self._ask(inv, famly_id, no, fp, retry=retry)
            return self.hold(famly_id, no, h.note)
        if plan.cancelled:
            return self._cancelled(plan, saved)
        if plan.skip:
            if saved and saved["status"] == store.INV_PUSHED:  # in Xero already: a skip now is a change, flagged
                return self._changed(saved, famly_id, no)
            if self.live and not saved:
                store.set_invoice(famly_id, self.site, store.INV_SKIPPED, self.store_path, invoice_no=no,
                                  note=plan.skip)
            return Row(famly_id, no, self.site, SKIPPED, 0, "", plan.skip)
        if saved and saved["status"] == store.INV_PUSHED:
            if saved["total_cents"] != plan.total:
                return self._changed(saved, famly_id, no)
            if self.live:
                self._advance_journals(plan)  # finish any a stopped run left (never in a dry run)
            return Row(famly_id, no, self.site, ALREADY, plan.total, saved["xero_invoice_id"] or "")
        if saved and saved["status"] in (store.INV_VOIDED,):
            return Row(famly_id, no, self.site, ALREADY, plan.total, saved["xero_invoice_id"] or "", "voided")
        contact_id = store.contact_for(plan.bill_payer_id, self.store_path)
        if not contact_id:
            return self.hold(famly_id, no, "no_xero_contact", plan.total)
        if not self.live:
            for m, c in sorted(plan.advance.items()):
                self.journal_rows.append(f"would journal 7102->1000 {m} {c / 100:.2f} (Famly {no})")
            if plan.fee_month:
                self.dry_7100[plan.fee_month] = self.dry_7100.get(plan.fee_month, 0) + plan.fee_7100
            return Row(famly_id, no, self.site, WOULD_PUSH, plan.total, "", _note(plan))
        return self._push(plan, saved, contact_id)

    def _push(self, plan: Plan, saved: dict | None, contact_id: str) -> Row:
        existing = []
        if saved and saved["status"] == store.INV_PENDING:  # a stopped run may have created it
            existing = [x for x in self.client.find_invoices(plan.reference) if x.get("Status") != "VOIDED"]
            if len(existing) > 1:
                return self.hold(plan.famly_id, plan.invoice_no, "duplicate_in_xero", plan.total)
        if not existing and not self._unarchive(plan, contact_id):  # before the note is cleared: told only once
            return self.hold(plan.famly_id, plan.invoice_no, "contact_archived", plan.total)
        store.set_invoice(plan.famly_id, self.site, store.INV_PENDING, self.store_path, invoice_no=plan.invoice_no,
                          total_cents=plan.total, fee_month=plan.fee_month, fee_7100_cents=plan.fee_7100, note=None,
                          bill_payer_id=plan.bill_payer_id or None)
        if existing:
            created = existing[0]
        else:
            try:
                created = self.client.create_invoice(plan.xero_invoice(contact_id))
            except xero.XeroError as exc:
                if exc.status_code != 400:
                    raise
                self.rejections.append((plan.invoice_no, exc.validation))
                return self.hold(plan.famly_id, plan.invoice_no, "xero_rejected", plan.total)
        store.set_invoice(plan.famly_id, self.site, store.INV_PUSHED, self.store_path,
                          xero_invoice_id=created["InvoiceID"], note=None,
                          xero_invoice_number=str(created.get("InvoiceNumber") or "") or None)
        logger.info("xero invoices: famly invoice %s pushed as %s", plan.famly_id, created["InvoiceID"])
        journal_note = self._advance_journals(plan)
        return Row(plan.famly_id, plan.invoice_no, self.site, PUSHED, plan.total, created["InvoiceID"],
                   ";".join(n for n in (_note(plan), journal_note) if n))

    def _unarchive(self, plan: Plan, contact_id: str) -> bool:
        """Xero takes no invoice for an archived contact: make it active first (archive.py archives it again once
        everything is settled). False when Xero refuses. The contacts are read once a run, at its first push."""
        if self.archived_ids is None:
            self.archived_ids = {c.get("ContactID") for c in self.client.list_contacts()
                                 if c.get("ContactStatus") == "ARCHIVED"}
        if contact_id not in self.archived_ids:
            return True
        try:
            self.client.save_contact({"ContactStatus": "ACTIVE"}, contact_id)
        except xero.XeroError as exc:
            if exc.status_code != 400:
                raise
            self.rejections.append((plan.invoice_no, exc.validation))
            return False
        self.archived_ids.discard(contact_id)
        logger.info("xero invoices: contact %s unarchived for famly invoice %s", contact_id, plan.famly_id)
        return True

    def _advance_journals(self, plan: Plan) -> str:
        for month, cents in sorted(plan.advance.items()):
            key = f"7102:{plan.famly_id}:{month}"
            saved = store.get_journal(key, self.store_path)
            if saved and saved["status"] in (store.J_POSTED, store.J_VOIDED):
                continue
            body = advance_journal(plan, month, cents)
            if not self._journal(key, "7102", month, cents, body, saved, plan.famly_id):
                if not saved or saved["status"] != store.J_HELD:
                    self.new_holds.append(f"Famly invoice {plan.invoice_no}: {HOLD_TEXT['journal_rejected']} "
                                          f"({month})")
                return "journal_rejected"
        return ""

    def _journal(self, key: str, kind: str, month: str, cents: int, body: dict, saved: dict | None,
                 famly_id: str | None) -> bool:
        """One journal, stored pending first; a pending one is looked up by Narration before resending."""
        found = []
        if saved and saved["status"] == store.J_PENDING:
            found = [j for j in self.client.find_journals(body["Narration"]) if j.get("Status") != "VOIDED"]
        store.set_journal(key, self.site, kind, month, cents, store.J_PENDING, self.store_path, famly_id)
        if found:
            journal = found[0]
        else:
            try:
                journal = self.client.create_journal(body)
            except xero.XeroError as exc:
                if exc.status_code != 400:
                    raise
                self.rejections.append((body["Narration"], exc.validation))
                store.set_journal(key, self.site, kind, month, cents, store.J_HELD, self.store_path, famly_id)
                return False
        store.set_journal(key, self.site, kind, month, cents, store.J_POSTED, self.store_path, famly_id,
                          journal["ManualJournalID"])
        self.journal_rows.append(f"journal {kind}->1000 {month} {cents / 100:.2f}")
        return True

    def _changed(self, saved: dict, famly_id: str, no: str) -> Row:
        if self.live and store.set_invoice(famly_id, self.site, store.INV_PUSHED, self.store_path,
                                           note="changed_after_push"):
            self.new_holds.append(f"Famly invoice {no}: {HOLD_TEXT['changed_after_push']}")
        return Row(famly_id, no, self.site, ALREADY, saved["total_cents"] or 0, saved["xero_invoice_id"] or "",
                   "changed_after_push")

    def _cancelled(self, plan: Plan, saved: dict | None) -> Row:
        if not saved or saved["status"] not in (store.INV_PUSHED, store.INV_PENDING):
            if saved and saved["status"] == store.INV_VOIDED:
                return Row(plan.famly_id, plan.invoice_no, self.site, ALREADY, 0, saved["xero_invoice_id"] or "",
                           "voided")
            if self.live and saved and saved["status"] == store.INV_HELD:  # held, then cancelled in Famly (e.g. City
                # 497): no longer waiting on anything, and its question or answer is gone with it
                store.set_invoice(plan.famly_id, self.site, store.INV_SKIPPED, self.store_path,
                                  note="cancelled_not_pushed")
                store.delete_decision(plan.famly_id, self.store_path)
            return Row(plan.famly_id, plan.invoice_no, self.site, SKIPPED, 0, "", "cancelled_not_pushed")
        xero_id = saved["xero_invoice_id"]
        if saved["status"] == store.INV_PENDING and not xero_id:
            ref = [x for x in self.client.find_invoices(plan.reference) if x.get("Status") != "VOIDED"]
            xero_id = ref[0]["InvoiceID"] if len(ref) == 1 else ""
            if not ref:
                if self.live:
                    store.set_invoice(plan.famly_id, self.site, store.INV_SKIPPED, self.store_path,
                                      note="cancelled_not_pushed")
                return Row(plan.famly_id, plan.invoice_no, self.site, SKIPPED, 0, "", "cancelled_not_pushed")
            if not xero_id:
                return self.hold(plan.famly_id, plan.invoice_no, "duplicate_in_xero")
        if not self.live:
            return Row(plan.famly_id, plan.invoice_no, self.site, WOULD_VOID, saved["total_cents"] or 0, xero_id)
        try:
            self.client.void_invoice(xero_id)
        except xero.XeroError as exc:
            if exc.status_code != 400:
                raise
            self.rejections.append((plan.invoice_no, exc.validation))
            return self.hold(plan.famly_id, plan.invoice_no, "void_rejected", saved["total_cents"] or 0)  # stays pushed
        store.set_invoice(plan.famly_id, self.site, store.INV_VOIDED, self.store_path, xero_invoice_id=xero_id,
                          note=None)
        reached = []
        for j in store.invoice_journals(plan.famly_id, self.store_path):
            if j["status"] == store.J_PENDING:  # a stopped run may have made it: look it up, never guess
                found = [x for x in self.client.find_journals(f"Famly {plan.invoice_no} advance fees {j['month']}")
                         if x.get("Status") != "VOIDED"]
                if not found:
                    store.set_journal(j["key"], self.site, j["kind"], j["month"], j["amount_cents"], store.J_VOIDED,
                                      self.store_path, plan.famly_id)
                    continue
                j["xero_journal_id"], j["status"] = found[0]["ManualJournalID"], store.J_POSTED
            if j["status"] != store.J_POSTED:
                continue
            if date.fromisoformat(j["month"] + "-01") > self.today:
                try:
                    self.client.void_journal(j["xero_journal_id"])
                except xero.XeroError as exc:
                    if exc.status_code != 400:
                        raise
                    self.flag(f"Famly invoice {plan.invoice_no} voided, but Xero refused to void its advance-fee "
                              f"journal for {j['month']}: void it by hand")
                    continue
                store.set_journal(j["key"], self.site, j["kind"], j["month"], j["amount_cents"], store.J_VOIDED,
                                  self.store_path, plan.famly_id)
            else:
                reached.append(j["month"])
        if reached:
            self.flag(f"Famly invoice {plan.invoice_no} voided, but its advance-fee journals for "
                      f"{', '.join(reached)} were already reached: reverse them by hand if needed")
        if saved["fee_month"] and date.fromisoformat(saved["fee_month"] + "-01") <= self.today:
            self.flag(f"Famly invoice {plan.invoice_no} voided after its 7100 fees for {saved['fee_month']} "
                      "were released to 1000: adjust by hand if needed")
        return Row(plan.famly_id, plan.invoice_no, self.site, VOIDED, saved["total_cents"] or 0, xero_id)

    # -- the 7100 release journals, once per site per month (on or after the 1st) --
    def release_7100(self) -> None:
        if not self.live:  # what a live run would add, from this dry run's invoices plus what is stored
            for month in sorted(set(self.dry_7100) | set(store.months_7100(self.site, self.store_path))):
                if date.fromisoformat(month + "-01") <= self.today:
                    due = store.fees_7100(self.site, month, self.store_path) + self.dry_7100.get(month, 0)
                    done = store.released_7100(self.site, month, self.store_path)
                    if due > done:
                        self.journal_rows.append(f"would journal 7100->1000 {month} {(due - done) / 100:.2f}")
            return
        for month in store.months_7100(self.site, self.store_path):
            if date.fromisoformat(month + "-01") > self.today:
                continue
            for j in store.journals_7100(self.site, month, (store.J_PENDING, store.J_HELD), self.store_path):
                # a release a stopped run left pending, or Xero rejected: finish it first (looked up, never doubled)
                n = int(j["key"].rsplit(":", 1)[1])
                if not self._journal(j["key"], "7100", month, j["amount_cents"],
                                     release_journal(month, n, j["amount_cents"]), j, None):
                    if j["status"] != store.J_HELD:
                        self.new_holds.append(f"7100 release {month}: Xero rejected the journal")
                    break
            else:
                self._release_more(month)

    def _release_more(self, month: str) -> None:
        due = store.fees_7100(self.site, month, self.store_path)
        done = store.released_7100(self.site, month, self.store_path)  # posted releases minus flagged drops
        if due < done:
            key = f"7100-drop:{self.site}:{month}:{store.count_drops(self.site, month, self.store_path) + 1}"
            if not store.get_journal(key, self.store_path):
                store.set_journal(key, self.site, "7100-drop", month, done - due, store.J_FLAGGED, self.store_path)
                self.flag(f"{month}: 7100 fees released to 1000 exceed what is still invoiced by "
                          f"{(done - due) / 100:.2f} (an invoice voided after release): adjust by hand")
            return
        if due == done:
            return
        n = store.count_7100(self.site, month, self.store_path) + 1
        key = f"7100:{self.site}:{month}:{n}"
        if not self._journal(key, "7100", month, due - done, release_journal(month, n, due - done), None, None):
            self.new_holds.append(f"7100 release {month}: Xero rejected the journal")


def decision_text(site: str, inv: dict, retry: bool = False) -> str:
    """The Slack question: the invoice's adjustment lines as Famly shows them, and what each button does."""
    lines = [ln for ln in inv.get("lines") or [] if isinstance(ln, dict)]
    def total(kind):
        return sum(Decimal(str(ln.get("amount") or 0)) for ln in lines if ln.get("type") == kind)
    adjust = "\n".join(f"• {ln.get('type')} {Decimal(str(ln.get('amount') or 0)):.2f} \"{ln.get('title') or ''}\""
                       for ln in lines if ln.get("type") in ADJUST_TYPES)
    return ((":warning: Your earlier choice does not fit this invoice's lines. " if retry else "")
            + f"*Xero invoice sync ({site})*: Famly invoice {inv.get('invoiceNo')} "
            f"(total £{Decimal(str(inv.get('amount') or 0)):.2f}) has adjustment lines I should not guess:\n{adjust}\n"
            f"Fees on it £{total('PLAN'):.2f}, ad hoc £{total('PURCHASE'):.2f}.\n"
            "*Fees*: take them off the fees. *Ad hoc*: off the ad hoc. *Split*: pro rata between both. "
            "*Leave out ad hoc*: push the fees only (ad hoc and these lines stay out of Xero). "
            "*Skip*: keep the whole invoice out of Xero. The next sync run applies it.")


def _note(plan: Plan) -> str:
    if plan.advance:
        return "advance_7102:" + ",".join(sorted(plan.advance))
    if plan.fee_month:
        return f"next_month_7100:{plan.fee_month}"
    return ""


SUMMARY_LINES = 30


def run_site(site: str, invoices: list[dict], urns: dict, client, live: bool, post: Callable[[str], None],
             today: date | None = None, limit: int | None = None, store_path: Path | None = None,
             ask: Callable[[str, str], object] | None = None) -> SiteRun:
    run = SiteRun(site, client, live, post, today or date.today(), store_path, ask)
    chosen = sorted(invoices, key=lambda i: (str(i.get("date") or ""), str(i.get("invoiceNo") or "")))
    try:
        for inv in chosen[:limit] if limit else chosen:
            run.rows.append(run.one(inv, urns))
            if live and inv.get("id") and inv.get("billPayerId"):
                store.note_invoice_payer(str(inv["id"]), str(inv["billPayerId"]), store_path)
        run.release_7100()
    finally:
        if run.new_holds:
            more = len(run.new_holds) - SUMMARY_LINES
            post(f"Xero invoice sync ({site}): {len(run.new_holds)} newly held, nothing written for them:\n"
                 + "\n".join(f"- {h}" for h in run.new_holds[:SUMMARY_LINES])
                 + (f"\n... and {more} more (see the latest reports/xero_invoices_live_*.csv)" if more > 0 else ""))
        if run.flags:
            post(f"Xero invoice sync ({site}): for the accountant:\n" + "\n".join(f"- {f}" for f in run.flags))
    return run


REPORTS = Path("reports")


def read_invoices(rest, institution_id: str, bill_payer_ids: list[str]) -> list[dict]:
    """Every Famly invoice of these bill payers (one read each; the site-wide listing's paging is unproven).
    A paged or unknown-shaped reply raises: never a partial list."""
    from actions.deposit import famly
    out: dict[str, dict] = {}
    for bp in bill_payer_ids:
        body = famly.list_invoices(rest, institution_id, bp)
        if isinstance(body, dict) and body.get("next"):
            raise xero.XeroError("Famly invoice listing is paged: not supported yet")
        rows = body if isinstance(body, list) else next(
            (body[k] for k in ("invoices", "result", "items") if isinstance(body, dict) and isinstance(body.get(k), list)),
            None)
        if rows is None:
            raise xero.XeroError("Famly invoice listing has an unknown shape")
        for inv in rows:
            if isinstance(inv, dict) and inv.get("id"):
                out[str(inv["id"])] = inv
    return list(out.values())


def write_csv(rows: list[Row], journal_rows: list[str], live: bool) -> Path:
    REPORTS.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = REPORTS / f"xero_invoices_{'live' if live else 'dryrun'}_{stamp}.csv"
    with open(path, "w", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(["famly_invoice_id", "invoice_no", "site", "outcome", "total", "xero_invoice_id", "note"])
        for r in rows:
            w.writerow([r.famly_invoice_id, r.invoice_no, r.site, r.outcome, f"{r.total_cents / 100:.2f}",
                        r.xero_invoice_id, r.note])
        for j in journal_rows:
            w.writerow(["", "", "", "journal", "", "", j])
    return path
