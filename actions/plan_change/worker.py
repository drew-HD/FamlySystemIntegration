"""The plan change worker: one pass over waiting and approved jobs (`plan-change-worker`, cron later).

  waiting   read the deal (HubSpot) and check it (reader.check). A change of hours that is asked for and approved on
            the deal is previewed through plan_update.runner.propose (Famly preview only, PLAN_UPDATE_MODE dry|live),
            then the Slack approval is posted (Approve / Reject) and the deal's famly_change_of_hours_status is set to
            pending. Anything else holds the job with a Slack notice (deal status untouched). A funding reconfirmation
            or advanced fee extension (Drew 2026-12-16) is previewed through extend.propose, gated the same way, and
            sets its own status property; once applied the deal's current dates take the new ones and its request
            properties are cleared (same PATCH as `applied`). An applied
            advanced fee extension also posts the invoice request (ask_for_invoice). A leave date (Drew
            2026-12-07) approved on the deal is previewed through leave.propose and gated the same way; it has no
            HubSpot status property, so only Slack reports it.
  approved  (Approve was clicked) written to Famly through plan_update.runner.commit, which runs every guard itself
            (PLAN_UPDATE_MODE=live, COMMIT_ENABLED, approved row not expired, date not passed, plans unchanged since the
            preview, one atomic claim, read-back). Only when PLAN_UPDATE_MODE=live and COMMIT_ENABLED=true; otherwise
            the job stays approved untouched. Committed -> job done, deal status applied. Refused, failed or a
            read-back mismatch -> job held, deal status needs_attention with the code as the note. Never retried.
The Slack click itself never writes. HubSpot status writes are one PATCH each, never retried; a failure is logged
and flagged in Slack and never undoes a Famly write. Logs carry ids and codes only.
"""

import logging
import os
import re
import secrets
from datetime import date
from typing import Callable

from actions.plan_update import runner as plan_update
from actions.plan_update import store as update_store
from core.hubspot import (CHANGE_OF_HOURS_APPLIED, CHANGE_OF_HOURS_NEEDS_ATTENTION, CHANGE_OF_HOURS_PENDING,
                          PLAN_CHANGE_STATUS_PROPERTIES)

from . import extend, leave, messages, reader, store

logger = logging.getLogger(__name__)
LOCK_NAME = "plan_changes.lock"


def _name(deal: dict | None) -> str:
    deal = deal or {}
    return " ".join(str(deal.get(k) or "").strip() for k in ("child_first_name", "child_last_name")).strip()


class Worker:
    def __init__(self, hub, notifier, *, propose: Callable | None = None, commit: Callable | None = None,
                 settings: plan_update.Settings | None = None, plans_reader: Callable | None = None,
                 catalogue: Callable | None = None, today: date | None = None,
                 leave_propose: Callable | None = None, leave_commit: Callable | None = None,
                 extend_propose: Callable | None = None, extend_commit: Callable | None = None):
        self.hub, self.notifier = hub, notifier
        self.propose = propose or plan_update.propose
        self.commit = commit or plan_update.commit
        self.leave_propose = leave_propose or leave.propose
        self.leave_commit = leave_commit or leave.commit
        self.extend_propose = extend_propose or extend.propose
        self.extend_commit = extend_commit or extend.commit
        self.settings = settings
        self.plans_reader, self.catalogue, self.today = plans_reader, catalogue, today
        self._stages = None

    def stages(self) -> dict:
        if self._stages is None:
            self._stages = self.hub.stage_names()
        return self._stages

    def hold(self, job: store.Job, codes: list[str], deal: dict | None = None) -> None:
        if not store.transition(job.id, job.status, store.HELD, hold_code=codes[0], approval_nonce=None):
            return
        logger.info("PLAN CHANGE HELD job=%s deal=%s kind=%s codes=%s", job.id, job.deal_id, job.kind,
                    ",".join(codes))
        self.notifier.notice(messages.hold_text(_name(deal), job.deal_id, job.kind, codes), deal_id=job.deal_id)

    def set_status(self, job: store.Job, value: str, note: str, deal: dict | None) -> None:
        """One PATCH of the kind's status on the deal; never raises, never retried. A leave date has no status."""
        if job.kind not in PLAN_CHANGE_STATUS_PROPERTIES:
            return
        try:
            self.hub.write_plan_change_status(job.deal_id, job.kind, value, note)
        except Exception as exc:  # noqa: BLE001 - a status write never undoes or blocks the Famly side
            logger.error("PLAN CHANGE STATUS job=%s deal=%s value=%s failed: %s", job.id, job.deal_id, value,
                         type(exc).__name__)
            self.notifier.notice(messages.status_failed_text(_name(deal), job.deal_id, value, job.kind), deal_id=job.deal_id)
            return
        logger.info("PLAN CHANGE STATUS job=%s deal=%s value=%s note=%s", job.id, job.deal_id, value, note or "-")

    def run_once(self) -> dict:
        """One pass, under a file lock next to the store: a second run at the same time does nothing."""
        import fcntl
        lock_path = store.store_path().with_name(LOCK_NAME)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                logger.info("PLAN CHANGE another run holds the lock; nothing done")
                return {"jobs": 0, "locked": True}
            jobs = store.jobs((store.WAITING, store.APPROVED))
            for job in jobs:
                try:
                    if job.status == store.APPROVED:
                        self.commit_job(job)
                    else:
                        self.process(job)
                except Exception as exc:  # noqa: BLE001 - one job must not stop the others; type only
                    logger.error("PLAN CHANGE job=%s failed: %s", job.id, type(exc).__name__)
                    fresh = store.get(job.id)
                    if fresh is not None and fresh.status in (store.WAITING, store.AWAITING_APPROVAL):
                        self.hold(fresh, ["preview_failed"])
                    elif fresh is not None and fresh.status == store.APPROVED:
                        # The write may have happened (e.g. the read-back raised): the update row says which.
                        self.settle_from_row(fresh, None, default="commit_failed")
            return {"jobs": len(jobs)}

    def process(self, job: store.Job) -> None:
        try:
            deal = self.hub.get_deal(job.deal_id, extra_properties=reader.PROPS)
        except Exception as exc:  # noqa: BLE001
            logger.warning("PLAN CHANGE deal read job=%s failed: %s", job.id, type(exc).__name__)
            return self.hold(job, ["deal_read_failed"])
        error, changes = reader.check(deal, self.stages(), plans_reader=self.plans_reader,
                                      catalogue=self.catalogue, today=self.today)
        if error:
            return self.hold(job, [error], deal)
        change = next(c for c in changes if c.kind == job.kind)
        if change.status == "none":
            return self.hold(job, ["not_requested"], deal)
        if change.errors:
            return self.hold(job, change.errors, deal)
        if not reader.is_approved(change):
            return self.hold(job, ["not_approved"], deal)
        if job.kind in extend.KINDS and change.request is None:
            return self.hold(job, ["end_date_unchanged" if change.status == "no_change"
                                   else "current_end_date_missing"], deal)
        try:
            if job.kind == leave.KIND:
                proposal = self.leave_propose(change.request, reader=self.plans_reader, today=self.today)
                text = messages.leave_gate_text(_name(deal), job.deal_id, proposal)
            elif job.kind in extend.KINDS:
                proposal = self.extend_propose(change.request, reader=self.plans_reader, catalogue=self.catalogue,
                                               today=self.today)
                if "funding_end_not_later" in change.notes:
                    proposal.warnings.append("The new funding end date is not later than the deal's current Funding End "
                                             "Date. Check it is right before approving.")
                text = messages.extend_gate_text(_name(deal), job.deal_id, change.request, proposal)
            else:
                proposal = self.propose(change.request, reader=self.plans_reader, today=self.today)
                text = messages.gate_text(_name(deal), job.deal_id, change, proposal)
        except (plan_update.PlanUpdateError, leave.LeaveError, extend.ExtendError) as exc:
            return self.hold(job, [exc.code], deal)
        except plan_update.PlanUpdateRefused:
            return self.hold(job, ["plan_update_off"], deal)
        nonce = secrets.token_hex(8)
        if not store.transition(job.id, store.WAITING, store.AWAITING_APPROVAL, update_id=proposal.update_id,
                                approval_nonce=nonce):
            return
        ref = self.notifier.gate(text, job.id, nonce, deal_id=job.deal_id)
        if ref is None:
            return self.hold(store.get(job.id), ["slack_post_failed"], deal)
        store.transition(job.id, store.AWAITING_APPROVAL, store.AWAITING_APPROVAL, slack_ref=ref)
        logger.info("PLAN CHANGE AWAITING APPROVAL job=%s deal=%s update_id=%s", job.id, job.deal_id,
                    proposal.update_id)
        self.set_status(job, CHANGE_OF_HOURS_PENDING, "", deal)

    # ------------------------------------------------------------------ approved -> Famly
    def _deal_for_names(self, job: store.Job) -> dict | None:
        try:
            return self.hub.get_deal(job.deal_id, extra_properties=reader.PROPS)
        except Exception as exc:  # noqa: BLE001 - only used for the child's name in Slack
            logger.warning("PLAN CHANGE deal read job=%s failed: %s", job.id, type(exc).__name__)
            return None

    def commit_hold(self, job: store.Job, code: str, deal: dict | None) -> None:
        if not store.transition(job.id, store.APPROVED, store.HELD, hold_code=code, approval_nonce=None):
            return
        logger.info("PLAN CHANGE HELD job=%s deal=%s kind=%s codes=%s", job.id, job.deal_id, job.kind, code)
        self.notifier.notice(messages.commit_hold_text(_name(deal), job.deal_id, code, job.kind), deal_id=job.deal_id)
        self.set_status(job, CHANGE_OF_HOURS_NEEDS_ATTENTION, code, deal)

    def applied(self, job: store.Job, deal: dict | None, new_plan_id) -> None:
        if not store.transition(job.id, store.APPROVED, store.DONE):
            return
        logger.info("PLAN CHANGE APPLIED job=%s deal=%s update_id=%s new_plan_id=%s", job.id, job.deal_id,
                    job.update_id, new_plan_id)
        self.notifier.notice(messages.applied_text(_name(deal), job.deal_id, job.kind), deal_id=job.deal_id)
        if job.kind in extend.KINDS:
            self.copy_end_dates(job, deal)
            if job.kind == extend.ADVANCED:
                self.ask_for_invoice(job, deal)
            return
        self.set_status(job, CHANGE_OF_HOURS_APPLIED, "", deal)

    def copy_end_dates(self, job: store.Job, deal: dict | None) -> None:
        """Applied in Famly: one PATCH puts the APPROVED dates on the deal and clears the request (Drew 2026-12-16).
        If the deal's request or current dates are no longer the approved ones (or cannot be read), only the status
        is written and a person is asked to check the dates. Never raises, never retried, never undoes Famly."""
        approved, same = None, False
        try:
            approved = extend.stored_request(job.update_id)
            child_id = str((deal or {}).get("famly_childid") or "").strip() or None
            same = approved is not None and deal is not None \
                and reader.extension(job.kind, deal, child_id).request == approved
        except Exception as exc:  # noqa: BLE001 - not comparable = not copied; a person is asked
            logger.error("PLAN CHANGE DATES job=%s compare failed: %s", job.id, type(exc).__name__)
        if not same:
            self.set_status(job, CHANGE_OF_HOURS_APPLIED, "", deal)
            self.notifier.notice(messages.dates_not_copied_text(_name(deal), job.deal_id, job.kind, approved),
                                 deal_id=job.deal_id)
            return
        try:
            self.hub.write_plan_change_applied(job.deal_id, job.kind, approved.new_end, approved.new_funding_end)
        except Exception as exc:  # noqa: BLE001 - never undoes or blocks the Famly side
            logger.error("PLAN CHANGE DATES job=%s deal=%s kind=%s failed: %s", job.id, job.deal_id, job.kind,
                         type(exc).__name__)
            self.notifier.notice(messages.dates_failed_text(_name(deal), job.deal_id, job.kind, approved),
                                 deal_id=job.deal_id)
            return
        logger.info("PLAN CHANGE DATES job=%s deal=%s kind=%s copied, request cleared", job.id, job.deal_id, job.kind)

    def ask_for_invoice(self, job: store.Job, deal: dict | None) -> None:
        """Slack: the months, estimates and total for the advanced fee invoice, tagging ADVANCED_FEE_INVOICE_SLACK (a
        Slack user id; unset = no tag). Posted once, after Famly reads back. Never raises, never writes anywhere."""
        advance = None
        try:
            advance = extend.saved_advance(job.update_id, reader=self.plans_reader)
        except Exception as exc:  # noqa: BLE001 - the message then asks for the figures to be read in Famly
            logger.error("PLAN CHANGE INVOICE job=%s figures failed: %s", job.id, type(exc).__name__)
        user = os.environ.get("ADVANCED_FEE_INVOICE_SLACK", "").strip()
        tag = f"<@{user}>" if re.fullmatch(r"[UW][A-Z0-9]+", user) else ""
        posted = self.notifier.notice(messages.advance_invoice_text(_name(deal), job.deal_id, advance, tag),
                                      deal_id=job.deal_id)
        logger.log(logging.INFO if posted else logging.ERROR, "PLAN CHANGE INVOICE job=%s deal=%s request %s", job.id,
                   job.deal_id, "posted" if posted else "NOT posted")

    def settle_from_row(self, job: store.Job, deal: dict | None, *, default: str) -> None:
        """Finish an approved job from its plan_update row: committed = applied; otherwise held with the code."""
        row = update_store.get(job.update_id) if job.update_id else None
        status = row.status if row is not None else None
        if status == update_store.COMMITTED:
            return self.applied(job, deal, None)
        if status == update_store.NEEDS_ATTENTION and row.detail and (
                job.kind == leave.KIND or row.detail in messages.COMMIT_TEXT):
            return self.commit_hold(job, row.detail, deal)
        code = {update_store.NEEDS_ATTENTION: "read_back_mismatch", update_store.FAILED: "commit_failed",
                update_store.COMMITTING: "commit_interrupted"}.get(status, default)
        self.commit_hold(job, code, deal)

    def commit_job(self, job: store.Job) -> None:
        settings = self.settings or plan_update.Settings.from_env()
        if settings.mode != "live" or not settings.commit_enabled:
            logger.info("PLAN CHANGE job=%s approved; not committed (PLAN_UPDATE_MODE=%s, COMMIT_ENABLED=%s)",
                        job.id, settings.mode, settings.commit_enabled)
            return
        if not job.update_id:
            return self.commit_hold(job, "commit_refused", self._deal_for_names(job))
        row = update_store.get(job.update_id)
        if row is not None and row.status == update_store.PREVIEWED and row.is_expired:
            return self.commit_hold(job, "commit_refused", self._deal_for_names(job))
        if row is not None and row.status == update_store.PREVIEWED:
            # The Slack click moves the job first and the update row just after: wait for the next pass.
            logger.info("PLAN CHANGE job=%s update row not approved yet; next pass", job.id)
            return
        commit = {leave.KIND: self.leave_commit, extend.FUNDING: self.extend_commit,
                  extend.ADVANCED: self.extend_commit}.get(job.kind, self.commit)
        extra = {"catalogue": self.catalogue} if job.kind in extend.KINDS else {}
        try:
            outcome = commit(job.update_id, confirm=True, settings=settings, reader=self.plans_reader,
                             today=self.today, **extra)
        except plan_update.PlanUpdateRefused as exc:
            logger.info("PLAN CHANGE COMMIT REFUSED job=%s update_id=%s: %s", job.id, job.update_id, exc)
            # A pass that crashed after writing leaves the job approved: the update row says what happened.
            return self.settle_from_row(job, self._deal_for_names(job), default="commit_refused")
        deal = self._deal_for_names(job)
        if outcome.status == update_store.COMMITTED:
            return self.applied(job, deal, outcome.new_plan_id)
        code = "read_back_mismatch" if outcome.status == update_store.NEEDS_ATTENTION else "commit_failed"
        if outcome.detail and outcome.status == update_store.NEEDS_ATTENTION and (
                job.kind == leave.KIND or outcome.detail in messages.COMMIT_TEXT):
            code = outcome.detail
        logger.info("PLAN CHANGE COMMIT job=%s update_id=%s status=%s", job.id, job.update_id, outcome.status)
        self.commit_hold(job, code, deal)
