"""The deposit worker: one pass over every active job (`deposit-worker`; as a service `deposit-worker --loop`: a quick
pass every 20 s for approved jobs and new waiting jobs, the full pass below every 10 minutes; see `loop_pass`).

  waiting            gather the facts (deal, child, plans, start, bill payer, deposits). Not there yet: keep
                     waiting (held after DEPOSIT_WAIT_DAYS). A gap: HOLD. Else plan and post the Slack approval.
  approved           re-gather and re-plan with today's date (amounts must match what was approved), then add
                     installment 1 and send its invoice (live only; dry: nothing is written).
  scheduled          (live only) each later installment's deposit is added the day before its date; on its date
                     (from 08:00 London) its own invoice is sent unless Famly's regular run covers the child
                     that month (re-checked against the child's start date then).
A write never repeats after an unclear outcome: see writes.py. Logs carry ids and codes only.
"""

import logging
import secrets
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from decimal import Decimal, InvalidOperation

from core.hubspot import DEPOSIT_STATUS_ADDED, DEPOSIT_STATUS_NEEDS_ATTENTION, DEPOSIT_STATUS_PAID

from . import config, famly, messages, planner, reads, store, writes

logger = logging.getLogger(__name__)

# Holds a person must check in Famly (or the server) before anything runs again: no Retry button.
NO_RETRY_HOLDS = frozenset({"deposit_exists", "not_live"})
LONDON = ZoneInfo("Europe/London")
PAID_LOOKBACK_DAYS = 90  # installment 1 invoices sent this recently are checked for payment on every full pass
ZERO_PAID_AFTER = timedelta(minutes=10)  # £0 deposit: deposit_added, then deposit_paid this long after (Drew 2026-12-11)
ZERO_TOTAL = "0.00"


class Worker:
    def __init__(self, hub, rest, gql, public, notifier, now: datetime | None = None):
        self.hub, self.rest, self.gql, self.public, self.notifier = hub, rest, gql, public, notifier
        self.now = (now or datetime.now(LONDON)).astimezone(LONDON)
        self.today = self.now.date()
        self._stages = None
        self._names: dict[str, str] = {}

    # ------------------------------------------------------------------ helpers
    def stages(self) -> dict:
        if self._stages is None:
            self._stages = self.hub.stage_names()
        return self._stages

    def name(self, job: store.Job, deal: dict | None = None) -> str:
        if deal is not None:
            self._names[job.deal_id] = reads.Facts(deal=deal, stage=("", "")).child_name()
        if job.deal_id not in self._names:
            try:
                self._names[job.deal_id] = reads.Facts(deal=self.hub.get_deposit_deal(job.deal_id),
                                                       stage=("", "")).child_name()
            except Exception:  # noqa: BLE001 - a name is only for the message
                self._names[job.deal_id] = ""
        return self._names[job.deal_id]

    def hold(self, job: store.Job, code: str) -> None:
        store.hold(job, code)
        held = store.get(job.id)
        # Retry only before approval (nothing in Famly yet) and not where a person must check Famly first.
        retry = (held is not None and held.resume_status == store.WAITING and code not in NO_RETRY_HOLDS
                 and hasattr(self.notifier, "hold_notice"))
        logger.info("DEPOSIT HELD job=%s code=%s retry=%s", job.id, code, retry)
        name = self.name(job)
        if retry:
            nonce = secrets.token_hex(8)
            store.update(job.id, approval_nonce=nonce)
            if not self.notifier.hold_notice(messages.hold_text(name, job.deal_id, code, retry=True), job.id, nonce, deal_id=job.deal_id):
                store.update(job.id, approval_nonce=None)
                self.notifier.notice(messages.hold_text(name, job.deal_id, code), deal_id=job.deal_id)
        else:
            self.notifier.notice(messages.hold_text(name, job.deal_id, code), deal_id=job.deal_id)
        self.status(job, DEPOSIT_STATUS_NEEDS_ATTENTION)

    def status(self, job: store.Job, value: str) -> None:
        """famly_deposit_status on the deal: live only. HubSpot never blocks Famly. Once the deal is deposit_paid
        nothing overwrites it (a later hold still goes to Slack)."""
        if not config.writes_allowed(job.deal_id):
            return
        if store.deal_paid(job.deal_id):
            logger.info("DEPOSIT status job=%s %s not written: the deal is deposit_paid", job.id, value)
            return
        try:
            self.hub.write_deposit_status(job.deal_id, value)
        except Exception as exc:  # noqa: BLE001
            logger.error("DEPOSIT status write job=%s failed: %s", job.id, type(exc).__name__)

    def writer(self, job: store.Job) -> famly.DepositWriter:
        return famly.DepositWriter(self.rest, self.gql, writes_allowed=config.writes_allowed(job.deal_id))

    # ------------------------------------------------------------------ the pass
    def run_once(self, only=None) -> dict:
        """One pass. `only(job) -> bool` limits it (the loop's quick pass); None = every active job.
        counts["ids"] = the job ids looked at."""
        mode = config.mode()
        counts = {"jobs": 0, "ids": []}
        if mode == config.MODE_OFF:
            return counts
        for job in store.jobs((store.WAITING, store.APPROVED, store.SCHEDULED)):
            if only is not None and not only(job):
                continue
            counts["jobs"] += 1
            counts["ids"].append(job.id)
            try:
                if job.status == store.WAITING:
                    self.plan(job)
                elif job.status == store.APPROVED:
                    self.first(job)
                elif job.status == store.SCHEDULED and mode == config.MODE_LIVE:
                    self.later(job)
            except writes.Held as held:
                self.hold(store.get(job.id), held.code)
            except Exception as exc:  # noqa: BLE001 - try again next pass; never a guess
                logger.error("DEPOSIT job=%s failed: %s", job.id, type(exc).__name__)
        if only is None:
            counts["paid"] = self.paid_check()
        return counts

    # ------------------------------------------------------------------ deposit paid (full pass only)
    def paid_payments(self, job: store.Job, since: str) -> Decimal:
        """The bill payer's confirmed, completed, not deleted payments dated on or after `since` (Famly takes a
        payment off the balance, not off an invoice; the deposit invoice is the payer's first, Drew 2026-12-08)."""
        total = Decimal("0")
        for p in famly.list_payments(self.rest, job.institution_id, job.bill_payer_id):
            if (p.get("confirmed") is True and p.get("transactionStatus") == "COMPLETED" and not p.get("deletedAt")
                    and isinstance(p.get("date"), str) and p["date"][:10] >= since):
                total += famly.amount_read(p.get("amount"))
        return total

    def paid_check(self) -> int:
        """Installment 1 paid -> famly_deposit_status = deposit_paid, ONCE (live only). Paid then no longer covered
        -> one Slack flag, HubSpot unchanged. Returns how many deals were marked paid.

        Famly's payments are per BILL PAYER, so siblings sharing one are judged together: their installment 1
        amounts summed against the payer's payments since the earliest of their invoices, all paid or none."""
        since = (self.today - timedelta(days=PAID_LOOKBACK_DAYS)).isoformat()
        groups: dict[tuple[str, str], list] = {}
        for job, inst in store.paid_candidates(since):
            if job.institution_id and job.bill_payer_id and inst.invoice_on:
                groups.setdefault((job.institution_id, job.bill_payer_id), []).append((job, inst))
        marked = 0
        for members in groups.values():
            lead = members[0][0]
            written = [inst for _, inst in members if inst.paid_state == store.PAID_WRITTEN]
            try:
                due = sum((inst.amount for _, inst in members), Decimal("0"))
                paid = self.paid_payments(lead, min(inst.invoice_on for _, inst in members)) >= due
                # A refund check looks only at what was due when those deals were marked: a sibling's NEW
                # deposit invoice raises the group's total but is not a refund.
                still = (not written or self.paid_payments(lead, min(i.invoice_on for i in written))
                         >= sum((i.amount for i in written), Decimal("0")))
            except (ValueError, InvalidOperation, TypeError, ArithmeticError) as exc:
                logger.error("DEPOSIT paid check job=%s unreadable: %s", lead.id, type(exc).__name__)
                continue
            except Exception as exc:  # noqa: BLE001 - try again next pass
                logger.error("DEPOSIT paid check job=%s failed: %s", lead.id, type(exc).__name__)
                continue
            for job, inst in members:
                marked += self._paid_one(job, inst, still if inst.paid_state == store.PAID_WRITTEN else paid)
        return marked

    def _paid_one(self, job: store.Job, inst: store.Inst, paid: bool) -> int:
        if inst.paid_state == store.PAID_NONE and paid:
            if not config.writes_allowed(job.deal_id):
                logger.info("DEPOSIT paid job=%s deal=%s (dry: deposit_paid not written)", job.id, job.deal_id)
                return 0
            try:
                self.hub.write_deposit_status(job.deal_id, DEPOSIT_STATUS_PAID)
            except Exception as exc:  # noqa: BLE001 - stays none: the next full pass tries again
                logger.error("DEPOSIT paid write job=%s failed: %s", job.id, type(exc).__name__)
                return 0
            store.paid_transition(job.id, store.PAID_NONE, store.PAID_WRITTEN)
            logger.info("DEPOSIT paid job=%s deal=%s child=%s: deposit_paid written", job.id, job.deal_id,
                        job.child_id)
            return 1
        if inst.paid_state == store.PAID_WRITTEN and not paid:
            if store.paid_transition(job.id, store.PAID_WRITTEN, store.PAID_FLAGGED):
                logger.info("DEPOSIT paid job=%s deal=%s no longer covered: flagged", job.id, job.deal_id)
                self.notifier.notice(messages.paid_reversed_text(self.name(job), job.deal_id, inst.amount), deal_id=job.deal_id)
        return 0

    def _facts_and_plan(self, job: store.Job):
        facts = reads.gather(self.hub, self.rest, self.public, job.deal_id, self.stages())
        if facts.code:
            return facts, None
        if planner.is_zero(facts.deal):      # £0: nothing for Famly (an empty plan)
            return facts, []
        try:
            return facts, planner.plan(facts.deal, self.today, facts.plan_start)
        except planner.Hold as exc:
            facts.code = exc.reason
            return facts, None

    def plan(self, job: store.Job) -> None:
        facts, insts = self._facts_and_plan(job)
        if facts.code in reads.NOT_READY:
            created = datetime.fromisoformat(job.created_at).date()
            if (self.today - created).days > config.wait_days():
                self.hold(job, "waited_too_long")
            return
        if facts.code:
            self.hold(job, facts.code)
            return
        if facts.deposits:
            self.hold(job, "deposit_exists")
            return
        if not insts:
            self.zero(job, facts)
            return
        self._save(job, facts, insts)
        nonce = secrets.token_hex(8)
        store.update(job.id, approval_nonce=nonce)
        text = messages.gate_text(facts.child_name(), job.deal_id, messages.preference_label(facts.deal), insts,
                                  dry=not config.writes_allowed(job.deal_id))
        ref = self.notifier.gate(text, job.id, nonce, deal_id=job.deal_id)
        if not ref:
            self.hold(store.get(job.id), "slack_post_failed")
            return
        store.transition(job.id, store.WAITING, store.AWAITING_APPROVAL, slack_ref=ref)
        logger.info("DEPOSIT awaiting approval job=%s installments=%s", job.id, len(insts))

    # ------------------------------------------------------------------ £0 deposit (Drew 2026-12-11)
    def is_zero_job(self, job: store.Job) -> bool:
        return job.total == ZERO_TOTAL and not store.installments(job.id)

    def zero(self, job: store.Job, facts) -> None:
        """A £0 deposit: nothing is added to Famly (it would be rejected) and there is no approval. Live: the deal's
        famly_deposit_status -> deposit_added (Deposit Pending) now, deposit_paid in `later` ZERO_PAID_AFTER later.
        A failed write leaves the job waiting: the next pass tries again."""
        name = self.name(job, facts.deal)
        if not config.writes_allowed(job.deal_id):
            store.transition(job.id, store.WAITING, store.DRY_DONE)
            self.notifier.notice(messages.done_text(name, job.deal_id, "£0 deposit (dry run): nothing was written."),
                                 deal_id=job.deal_id)
            return
        try:
            self.hub.write_deposit_status(job.deal_id, DEPOSIT_STATUS_ADDED)
        except Exception as exc:  # noqa: BLE001 - stays waiting: tried again next pass
            logger.error("DEPOSIT zero job=%s deposit_added write failed: %s", job.id, type(exc).__name__)
            return
        store.transition(job.id, store.WAITING, store.SCHEDULED, child_id=facts.child_id,
                         institution_id=facts.institution_id, bill_payer_id=facts.bill_payer_id,
                         preference=planner.preference_of(facts.deal)[0], total=ZERO_TOTAL,
                         plan_start=facts.plan_start.isoformat())
        logger.info("DEPOSIT zero job=%s deal=%s: deposit_added written, nothing for Famly", job.id, job.deal_id)
        self.notifier.notice(messages.done_text(name, job.deal_id, "£0 deposit, so nothing was added to Famly. "
                                                "Deposit Pending now, Deposit Paid in about 10 minutes."),
                             deal_id=job.deal_id)

    def zero_paid(self, job: store.Job) -> None:
        """The second step of a £0 deposit: deposit_paid once ZERO_PAID_AFTER has passed since deposit_added
        (the job's updated_at). A failed write keeps the job scheduled: the next full pass tries again."""
        if self.now - datetime.fromisoformat(job.updated_at) < ZERO_PAID_AFTER:
            return
        if not planner.is_zero(self.hub.get_deposit_deal(job.deal_id)):   # changed in the wait: a person looks
            raise writes.Held("plan_changed")
        try:
            self.hub.write_deposit_status(job.deal_id, DEPOSIT_STATUS_PAID)
        except Exception as exc:  # noqa: BLE001
            logger.error("DEPOSIT zero job=%s deposit_paid write failed: %s", job.id, type(exc).__name__)
            return
        store.transition(job.id, store.SCHEDULED, store.DONE)
        logger.info("DEPOSIT zero job=%s deal=%s: deposit_paid written", job.id, job.deal_id)
        self.notifier.notice(messages.done_text(self.name(job), job.deal_id, "£0 deposit marked Deposit Paid."),
                             deal_id=job.deal_id)

    def _save(self, job, facts, insts) -> None:
        store.update(job.id, child_id=facts.child_id, institution_id=facts.institution_id,
                     bill_payer_id=facts.bill_payer_id, preference=planner.preference_of(facts.deal)[0],
                     total=str(planner.total_of(insts)), plan_start=facts.plan_start.isoformat())
        # Every installment is stored with an invoice date (its own date): whether Famly's regular run covers a
        # later one is decided again ON that date, against the child's start date then.
        store.save_installments(job.id, [{"number": i.number, "amount": i.amount, "on_date": i.on.isoformat(),
                                          "invoice_on": (i.invoice_on or i.on).isoformat()} for i in insts])

    def first(self, job: store.Job) -> None:
        name_deal = None
        saved = store.installments(job.id)
        first = saved[0] if saved else None
        untouched = first is not None and first.deposit_state == store.D_PENDING and first.invoice_state == store.I_DUE
        if not config.writes_allowed(job.deal_id):
            if config.mode() == config.MODE_DRY and untouched:
                store.transition(job.id, store.APPROVED, store.DRY_DONE)
                self.notifier.notice(messages.done_text(self.name(job), job.deal_id,
                                                        "approved in dry run; nothing was written."), deal_id=job.deal_id)
            else:                                       # not live, and part of it was already written
                self.hold(job, "not_live")
            return
        if first is None:
            self.hold(job, "plan_changed")
            return
        if untouched:
            facts, insts = self._facts_and_plan(job)
            name_deal = facts.deal
            if facts.code:
                self.hold(job, facts.code)
                return
            if [i.amount for i in insts] != [i.amount for i in saved]:
                self.hold(job, "plan_changed")
                return
            if (facts.child_id, facts.institution_id, facts.bill_payer_id) != \
                    (job.child_id, job.institution_id, job.bill_payer_id):
                self.hold(job, "famly_ids_changed")
                return
            if facts.deposits:
                self.hold(job, "deposit_exists")
                return
            # The later installments keep the dates shown in Slack; the second must still be more than 14 days
            # away, else the approval is out of date (cancel and enqueue again).
            if len(saved) > 1 and (date.fromisoformat(saved[1].on_date) - self.today).days <= planner.MIN_DAYS_TO_SECOND:
                self.hold(job, "plan_changed")
                return
            if not store.redate_first(job.id, self.today.isoformat()):   # "added on approval": dated today
                self.hold(job, "plan_changed")
                return
        job = store.get(job.id)
        first = store.installments(job.id)[0]
        writer = self.writer(job)
        writes.add_deposit(writer, self.rest, job, first)
        writes.send_invoice(writer, self.gql, job, store.installments(job.id)[0], self.today)
        more = len(store.installments(job.id)) > 1
        store.transition(job.id, store.APPROVED, store.SCHEDULED if more else store.DONE)
        self.status(job, DEPOSIT_STATUS_ADDED)
        self.notifier.notice(messages.done_text(self.name(job, name_deal), job.deal_id,
                                                f"{messages.money(first.amount)} added and invoiced."), deal_id=job.deal_id)

    def later(self, job: store.Job) -> None:
        if self.is_zero_job(job):
            self.zero_paid(job)
            return
        for inst in store.installments(job.id)[1:]:
            on = date.fromisoformat(inst.on_date)
            if inst.deposit_state != store.D_ADDED and self.today >= on - timedelta(days=1):
                self._same_payer(job)
                writes.add_deposit(self.writer(job), self.rest, job, inst)
                self.notifier.notice(messages.done_text(self.name(job), job.deal_id,
                                                        f"installment {inst.number} ({messages.money(inst.amount)},"
                                                        f" dated {messages.fmt_date(on)}) added."), deal_id=job.deal_id)
                inst = [i for i in store.installments(job.id) if i.number == inst.number][0]
            if (inst.invoice_state == store.I_DUE and inst.deposit_state == store.D_ADDED
                    and self.today >= date.fromisoformat(inst.invoice_on)
                    and self.now.hour >= config.INVOICE_SEND_HOUR_LONDON):
                start = reads.child_start(self.rest.get(f"/v2/children/{job.child_id}/summary"))
                if start is None:
                    raise writes.Held("start_date_missing")
                if planner.regular_run_covers(on, start):
                    store.inst_transition(job.id, inst.number, "invoice_state", store.I_DUE, store.I_COVERED)
                    continue
                self._same_payer(job)
                writes.send_invoice(self.writer(job), self.gql, job, inst, self.today)
                self.notifier.notice(messages.done_text(self.name(job), job.deal_id,
                                                        f"installment {inst.number} invoiced."), deal_id=job.deal_id)
        left = [i for i in store.installments(job.id)
                if i.deposit_state != store.D_ADDED or i.invoice_state not in (store.I_SENT, store.I_COVERED)]
        if not left:
            store.transition(job.id, store.SCHEDULED, store.DONE)
            logger.info("DEPOSIT done job=%s", job.id)

    def _same_payer(self, job: store.Job) -> None:
        payer, code = reads.the_bill_payer(self.public, job.institution_id, job.child_id)
        if code or payer != job.bill_payer_id:
            raise writes.Held(code or "bill_payer_changed")


# --------------------------------------------------------------------------- the service loop
LOCK_NAME = "deposit_worker.lock"


def lock_path():
    return store.store_path().with_name(LOCK_NAME)


class LoopState:
    """What the loop remembers between passes (in memory only): when the last full pass ran, the job ids seen."""

    def __init__(self):
        self.last_full: float | None = None
        self.seen: set[str] = set()


def loop_pass(make_worker, state: LoopState, sweep: float, clock=time.monotonic) -> dict | None:
    """One loop pass under the lock, with a FRESH Worker (today's date, stage names). The full pass every `sweep`
    seconds (and first); otherwise a quick pass over approved jobs and waiting jobs not seen before. None = locked."""
    from core.worker_loop import file_lock

    with file_lock(lock_path()) as got:
        if not got:
            logger.info("DEPOSIT another run holds the lock; nothing done")
            return None
        full = state.last_full is None or clock() - state.last_full >= sweep
        if full:
            counts = make_worker().run_once()
            state.last_full = clock()
        else:
            counts = make_worker().run_once(
                only=lambda j: j.status == store.APPROVED or (j.status == store.WAITING and j.id not in state.seen))
        state.seen.update(counts.get("ids") or [])
        counts["full"] = full
        return counts
