"""Plan changes step 7: an approved change of hours is committed to Famly by the worker and the deal's
famly_change_of_hours_status is set. Fakes only."""

import unittest
from datetime import datetime, timezone
from unittest import mock

from actions.plan_change import store
from actions.plan_change.worker import Worker
from actions.plan_update import runner as plan_update
from actions.plan_update import store as update_store
from actions.plan_write import runner as plan_runner
from core.hubspot import (CHANGE_OF_HOURS_STATUS_PROPERTY, PLAN_CHANGE_NOTE_PROPERTY, WRITABLE_DEAL_PROPERTIES,
                          HubSpotDealWriter)
from tests.test_plan_change_approve import CATALOGUE, CHILD, DEAL, TODAY, Base, FakeHub, FakeNotifier, plans

LIVE = plan_update.Settings(mode="live", commit_enabled=True)


class CommitBase(Base):
    def setUp(self):
        super().setUp()
        self.commits = []

    def approved_job(self, deal_id=DEAL, update_id="upd-1"):
        _, job = store.enqueue(deal_id, "change_of_hours")
        store.transition(job.id, store.WAITING, store.AWAITING_APPROVAL, update_id=update_id, approval_nonce="n")
        store.transition(job.id, store.AWAITING_APPROVAL, store.APPROVED, approval_nonce=None)
        return job.id

    def fake_commit(self, outcome=None, error=None):
        def commit(update_id, **kw):
            self.commits.append((update_id, kw))
            if error:
                raise error
            return outcome or plan_update.CommitOutcome(update_store.COMMITTED, new_plan_id="p2")
        return commit

    def run_pass(self, commit=None, settings=LIVE, hub=None):
        self.hub, self.notifier = hub or FakeHub(), FakeNotifier()
        Worker(self.hub, self.notifier, propose=self.propose, commit=commit or self.fake_commit(),
               settings=settings, plans_reader=plans, catalogue=lambda: CATALOGUE, today=TODAY).run_once()

    def save_row(self, status, fingerprint="stale", update_id="upd-1"):
        update_store.save(update_store.Update(
            update_id=update_id, child_id=CHILD, effective_date="2027-01-04", old_plan_id="p1",
            fingerprint=fingerprint, body={"plan": {"childId": CHILD}}, status=status,
            created_at=datetime.now(timezone.utc).isoformat()))


class CommitTests(CommitBase):
    def test_approved_job_is_committed_once_and_marked_applied(self):
        job_id = self.approved_job()
        self.run_pass()
        self.assertEqual(len(self.commits), 1)
        update_id, kw = self.commits[0]
        self.assertEqual((update_id, kw["confirm"], kw["settings"]), ("upd-1", True, LIVE))
        self.assertEqual(store.get(job_id).status, store.DONE)
        self.assertEqual(self.hub.statuses, [(DEAL, "applied", "")])
        self.assertIn("Alice Smith", self.notifier.notices[0])
        self.run_pass()                                          # done is not active: never committed again
        self.assertEqual(len(self.commits), 1)
        self.assertEqual(store.enqueue(DEAL, "change_of_hours")[0], store.CREATED)

    def test_not_live_or_commit_disabled_leaves_the_job_approved(self):
        job_id = self.approved_job()
        for settings in (plan_update.Settings(mode="dry", commit_enabled=True),
                         plan_update.Settings(mode="live", commit_enabled=False),
                         plan_update.Settings(mode="off", commit_enabled=True)):
            with self.subTest(settings):
                self.run_pass(settings=settings)
                self.assertEqual((self.commits, self.hub.statuses, self.notifier.notices), ([], [], []))
                self.assertEqual(store.get(job_id).status, store.APPROVED)

    def test_bad_outcomes_hold_and_mark_needs_attention(self):
        cases = [
            ("read_back_mismatch", self.fake_commit(plan_update.CommitOutcome(update_store.NEEDS_ATTENTION))),
            ("commit_failed", self.fake_commit(plan_update.CommitOutcome(update_store.FAILED))),
            ("commit_refused", self.fake_commit(error=plan_update.PlanUpdateRefused("plans changed"))),
            ("commit_failed", self.fake_commit(error=RuntimeError("boom"))),
        ]
        for number, (code, commit) in enumerate(cases, start=1):
            with self.subTest(code=code, number=number):
                job_id = self.approved_job(deal_id=str(number))
                self.run_pass(commit=commit)
                job = store.get(job_id)
                self.assertEqual((job.status, job.hold_code), (store.HELD, code))
                self.assertEqual(self.hub.statuses, [(str(number), "needs_attention", code)])
                self.assertIn("not applied", self.notifier.notices[0])
                self.run_pass(commit=commit)                     # held: never retried
        self.assertEqual(len(self.commits), len(cases))

    def test_a_later_plan_code_reaches_the_hold_and_the_deal(self):
        job_id = self.approved_job()
        self.run_pass(commit=self.fake_commit(plan_update.CommitOutcome(update_store.NEEDS_ATTENTION,
                                                                        detail="later_plan_not_set")))
        job = store.get(job_id)
        self.assertEqual((job.status, job.hold_code), (store.HELD, "later_plan_not_set"))
        self.assertEqual(self.hub.statuses, [(DEAL, "needs_attention", "later_plan_not_set")])
        self.assertIn("NOT changed", self.notifier.notices[0])

    def test_status_write_failure_never_undoes_the_famly_write(self):
        job_id = self.approved_job()
        self.run_pass(hub=FakeHub(write_error=RuntimeError("hubspot down")))
        self.assertEqual(store.get(job_id).status, store.DONE)
        self.assertEqual(len(self.commits), 1)
        self.assertTrue(any("Set it by hand" in n for n in self.notifier.notices))

    def test_job_without_update_id_is_held_without_committing(self):
        job_id = self.approved_job(update_id=None)
        self.run_pass()
        self.assertEqual((store.get(job_id).hold_code, self.commits), ("commit_refused", []))


class RealGuardTests(CommitBase):
    """The real plan_update.commit: its guards run and Famly's writer is never reached when they refuse."""

    def test_plans_changed_since_preview_is_refused_and_nothing_sent(self):
        job_id = self.approved_job()
        self.save_row(update_store.APPROVED, fingerprint="stale")
        with mock.patch.object(plan_runner, "commit") as famly_write:
            self.run_pass(commit=plan_update.commit)
        famly_write.assert_not_called()
        self.assertEqual(store.get(job_id).hold_code, "commit_refused")
        self.assertEqual(update_store.get("upd-1").status, update_store.APPROVED)

    def test_a_crash_after_the_write_is_recognised_from_the_update_row(self):
        cases = ((update_store.COMMITTED, (store.DONE, None, "applied")),
                 (update_store.COMMITTING, (store.HELD, "commit_interrupted", "needs_attention")),
                 (update_store.NEEDS_ATTENTION, (store.HELD, "read_back_mismatch", "needs_attention")),
                 (update_store.FAILED, (store.HELD, "commit_failed", "needs_attention")))
        for number, (row_status, expected) in enumerate(cases, start=1):
            with self.subTest(row_status):
                job_id = self.approved_job(deal_id=str(number), update_id=f"upd-{number}")
                self.save_row(row_status, fingerprint=plan_update.fingerprint(plans(CHILD).plans),
                              update_id=f"upd-{number}")
                with mock.patch.object(plan_runner, "commit") as famly_write:
                    self.run_pass(commit=plan_update.commit)
                famly_write.assert_not_called()
                job = store.get(job_id)
                self.assertEqual((job.status, job.hold_code, self.hub.statuses[0][1]), expected)


    def test_read_back_raising_after_the_write_is_not_reported_as_refused(self):
        job_id = self.approved_job()
        self.save_row(update_store.APPROVED, fingerprint=plan_update.fingerprint(plans(CHILD).plans))
        calls = []

        def reader(child_id):
            calls.append(child_id)
            if len(calls) > 1:                              # the read-back after the write
                raise RuntimeError("famly read failed")
            return plans(child_id)
        self.hub, self.notifier = FakeHub(), FakeNotifier()
        with mock.patch.object(plan_runner, "commit") as famly_write:
            Worker(self.hub, self.notifier, propose=self.propose, commit=plan_update.commit, settings=LIVE,
                   plans_reader=reader, catalogue=lambda: CATALOGUE, today=TODAY).run_once()
        famly_write.assert_called_once()
        self.assertEqual(store.get(job_id).hold_code, "commit_interrupted")
        self.assertEqual(self.hub.statuses, [(DEAL, "needs_attention", "commit_interrupted")])

    def test_update_row_not_yet_approved_waits_for_the_next_pass(self):
        job_id = self.approved_job()
        self.save_row(update_store.PREVIEWED)
        self.run_pass(commit=plan_update.commit)
        self.assertEqual((store.get(job_id).status, self.hub.statuses), (store.APPROVED, []))
        with mock.patch.object(update_store.Update, "is_expired", new_callable=mock.PropertyMock,
                               return_value=True):          # never approved and now expired: held, not skipped
            self.run_pass(commit=plan_update.commit)
        self.assertEqual(store.get(job_id).hold_code, "commit_refused")


class WriterTests(unittest.TestCase):
    def test_one_patch_with_status_and_code_only(self):
        self.assertNotIn(CHANGE_OF_HOURS_STATUS_PROPERTY, WRITABLE_DEAL_PROPERTIES)
        writer = HubSpotDealWriter(token="test-token")
        with mock.patch.object(writer, "_call") as call:
            writer.write_plan_change_status("1", "change_of_hours", "needs_attention", "read_back_mismatch")
            for value, note in (("done", ""), ("applied", "Alice Smith"), ("applied", None)):
                with self.assertRaises(ValueError):
                    writer.write_plan_change_status("1", "change_of_hours", value, note)
        call.assert_called_once_with("PATCH", "/crm/v3/objects/deals/1", json_body={"properties": {
            CHANGE_OF_HOURS_STATUS_PROPERTY: "needs_attention", PLAN_CHANGE_NOTE_PROPERTY: "read_back_mismatch"}},
            attempts=1)


if __name__ == "__main__":
    unittest.main()
