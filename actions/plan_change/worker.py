"""The plan change worker: one pass over waiting jobs (`plan-change-worker`, cron later).

  waiting  read the deal (HubSpot) and check it (reader.check). A change of hours that is asked for and approved on
           the deal is previewed through plan_update.runner.propose (Famly preview only, PLAN_UPDATE_MODE dry|live),
           then the Slack approval is posted (Approve / Reject). Anything else holds the job with a Slack notice:
           funding reconfirmation and advanced fee extension are `not_supported_yet` (plan_update cannot write them).
Nothing here writes to Famly or HubSpot. Logs carry ids and codes only.
"""

import logging
import secrets
from datetime import date
from typing import Callable

from actions.plan_update import runner as plan_update

from . import messages, reader, store

logger = logging.getLogger(__name__)
LOCK_NAME = "plan_changes.lock"


def _name(deal: dict | None) -> str:
    deal = deal or {}
    return " ".join(str(deal.get(k) or "").strip() for k in ("child_first_name", "child_last_name")).strip()


class Worker:
    def __init__(self, hub, notifier, *, propose: Callable | None = None, plans_reader: Callable | None = None,
                 catalogue: Callable | None = None, today: date | None = None):
        self.hub, self.notifier = hub, notifier
        self.propose = propose or plan_update.propose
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
            jobs = store.jobs((store.WAITING,))
            for job in jobs:
                try:
                    self.process(job)
                except Exception as exc:  # noqa: BLE001 - one job must not stop the others; type only
                    logger.error("PLAN CHANGE job=%s failed: %s", job.id, type(exc).__name__)
                    fresh = store.get(job.id)
                    if fresh is not None and fresh.status in (store.WAITING, store.AWAITING_APPROVAL):
                        self.hold(fresh, ["preview_failed"])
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
