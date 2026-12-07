"""The plan change worker: one pass over waiting and approved jobs (`plan-change-worker`, cron later).

  waiting   read the deal (HubSpot) and check it (reader.check). A change of hours that is asked for and approved on
            the deal is previewed through plan_update.runner.propose (Famly preview only, PLAN_UPDATE_MODE dry|live),
            then the Slack approval is posted (Approve / Reject) and the deal's famly_change_of_hours_status is set to
            pending. Anything else holds the job with a Slack notice (deal status untouched): funding reconfirmation
            and advanced fee extension are `not_supported_yet` (plan_update cannot write them).
  approved  (Approve was clicked) written to Famly through plan_update.runner.commit, which runs every guard itself
            (PLAN_UPDATE_MODE=live, COMMIT_ENABLED, approved row not expired, date not passed, plans unchanged since the
            preview, one atomic claim, read-back). Only when PLAN_UPDATE_MODE=live and COMMIT_ENABLED=true; otherwise
            the job stays approved untouched. Committed -> job done, deal status applied. Refused, failed or a
            read-back mismatch -> job held, deal status needs_attention with the code as the note. Never retried.
The Slack click itself never writes. HubSpot status writes are one PATCH each, never retried; a failure is logged
and flagged in Slack and never undoes a Famly write. Logs carry ids and codes only.
"""

import logging
import secrets
from datetime import date
from typing import Callable

from actions.plan_update import runner as plan_update
from actions.plan_update import store as update_store
from core.hubspot import CHANGE_OF_HOURS_APPLIED, CHANGE_OF_HOURS_NEEDS_ATTENTION, CHANGE_OF_HOURS_PENDING

from . import messages, reader, store

logger = logging.getLogger(__name__)
LOCK_NAME = "plan_changes.lock"


def _name(deal: dict | None) -> str:
    deal = deal or {}
    return " ".join(str(deal.get(k) or "").strip() for k in ("child_first_name", "child_last_name")).strip()


class Worker:
    def __init__(self, hub, notifier, *, propose: Callable | None = None, commit: Callable | None = None,
                 settings: plan_update.Settings | None = None, plans_reader: Callable | None = None,
                 catalogue: Callable | None = None, today: date | None = None):
        self.hub, self.notifier = hub, notifier
        self.propose = propose or plan_update.propose
        self.commit = commit or plan_update.commit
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
        self.notifier.notice(messages.hold_text(_name(deal), job.deal_id, job.kind, codes))

    def set_status(self, job: store.Job, value: str, note: str, deal: dict | None) -> None:
        """One PATCH of the deal's change of hours status; never raises, never retried."""
        try:
            self.hub.write_change_of_hours_status(job.deal_id, value, note)
        except Exception as exc:  # noqa: BLE001 - a status write never undoes or blocks the Famly side
            logger.error("PLAN CHANGE STATUS job=%s deal=%s value=%s failed: %s", job.id, job.deal_id, value,
                         type(exc).__name__)
            self.notifier.notice(messages.status_failed_text(_name(deal), job.deal_id, value))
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
                        self.commit_hold(fresh, "commit_failed", None)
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
        if job.kind != "change_of_hours":
            return self.hold(job, ["not_supported_yet"], deal)
        if (change.approval or "").strip().lower() != "yes":
            return self.hold(job, ["not_approved"], deal)
        try:
            proposal = self.propose(change.request, reader=self.plans_reader, today=self.today)
        except plan_update.PlanUpdateError as exc:
            return self.hold(job, [exc.code], deal)
        except plan_update.PlanUpdateRefused:
            return self.hold(job, ["plan_update_off"], deal)
        nonce = secrets.token_hex(8)
        if not store.transition(job.id, store.WAITING, store.AWAITING_APPROVAL, update_id=proposal.update_id,
                                approval_nonce=nonce):
            return
        ref = self.notifier.gate(messages.gate_text(_name(deal), job.deal_id, change, proposal), job.id, nonce)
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
        self.notifier.notice(messages.commit_hold_text(_name(deal), job.deal_id, code))
        self.set_status(job, CHANGE_OF_HOURS_NEEDS_ATTENTION, code, deal)

    def applied(self, job: store.Job, deal: dict | None, new_plan_id) -> None:
        if not store.transition(job.id, store.APPROVED, store.DONE):
            return
        logger.info("PLAN CHANGE APPLIED job=%s deal=%s update_id=%s new_plan_id=%s", job.id, job.deal_id,
                    job.update_id, new_plan_id)
        self.notifier.notice(messages.applied_text(_name(deal), job.deal_id))
        self.set_status(job, CHANGE_OF_HOURS_APPLIED, "", deal)

    def commit_job(self, job: store.Job) -> None:
        settings = self.settings or plan_update.Settings.from_env()
        if settings.mode != "live" or not settings.commit_enabled:
            logger.info("PLAN CHANGE job=%s approved; not committed (PLAN_UPDATE_MODE=%s, COMMIT_ENABLED=%s)",
                        job.id, settings.mode, settings.commit_enabled)
            return
        if not job.update_id:
            return self.commit_hold(job, "commit_refused", self._deal_for_names(job))
        try:
            outcome = self.commit(job.update_id, confirm=True, settings=settings, reader=self.plans_reader,
                                  today=self.today)
        except plan_update.PlanUpdateRefused as exc:
            logger.info("PLAN CHANGE COMMIT REFUSED job=%s update_id=%s: %s", job.id, job.update_id, exc)
            deal = self._deal_for_names(job)
            # A pass that crashed after writing leaves the job approved: the update row says what happened.
            row = update_store.get(job.update_id)
            if row is not None and row.status == update_store.COMMITTED:
                return self.applied(job, deal, None)
            code = ("read_back_mismatch" if row is not None and row.status == update_store.NEEDS_ATTENTION
                    else "commit_failed" if row is not None and row.status == update_store.FAILED
                    else "commit_interrupted" if row is not None and row.status == update_store.COMMITTING
                    else "commit_refused")
            return self.commit_hold(job, code, deal)
        deal = self._deal_for_names(job)
        if outcome.status == update_store.COMMITTED:
            return self.applied(job, deal, outcome.new_plan_id)
        code = "read_back_mismatch" if outcome.status == update_store.NEEDS_ATTENTION else "commit_failed"
        logger.info("PLAN CHANGE COMMIT job=%s update_id=%s status=%s", job.id, job.update_id, outcome.status)
        self.commit_hold(job, code, deal)
