"""Plan changes step 6: enqueue webhook, worker (preview -> Slack approval, holds), Approve/Reject clicks. Fakes only."""

import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

from actions.plan_change import approval, store, web
from actions.plan_change.worker import Worker
from actions.plan_update import runner as plan_update
from actions.read_child_plans.runner import Plan, PlanPart, SessionBooking
from integrations import slack

DEAL, CHILD = "777", "11111111-2222-3333-4444-555555555555"
TODAY = date(2026, 12, 4)
CATALOGUE = {"institutions": {"HDCITY": {"non_funded": {"morning": "nf-am", "afternoon": "nf-pm",
                                                        "full_day": "nf-day"}}}}
STAGES = {"s_ops": ("Operations", "Enrolled"), "s_adhoc": ("Ad Hoc", "Approved")}


def deal(**over):
    base = {"dealstage": "s_ops", "famly_childid": CHILD, "child_first_name": "Alice", "child_last_name": "Smith",
            "change_of_hours": "Yes", "change_of_hours_start_date": "2027-01-04", "change_of_hours_approval": "Yes",
            "monday__change_of_hours_": "Full Day", "tuesday__change_of_hours_": "Morning",
            "wednesday__change_of_hours_": "None", "thursday__change_of_hours_": "None",
            "friday__change_of_hours_": "None", "saturday__change_of_hours_": "None"}
    base.update(over)
    return base


class FakeHub:
    def __init__(self, d=None, error=None, write_error=None):
        self.deal, self.error, self.write_error = d or deal(), error, write_error
        self.statuses, self.kinds, self.applied = [], [], []

    def get_deal(self, deal_id, extra_properties=()):
        if self.error:
            raise self.error
        return dict(self.deal)

    def write_plan_change_status(self, deal_id, kind, value, note=""):
        if self.write_error:
            raise self.write_error
        self.kinds.append(kind)
        self.statuses.append((deal_id, value, note))

    def write_plan_change_applied(self, deal_id, kind, new_end, new_funding_end):
        if self.write_error:
            raise self.write_error
        self.applied.append((deal_id, kind, str(new_end), str(new_funding_end)))

    def stage_names(self):
        return STAGES


class FakeNotifier:
    def __init__(self, ref="C1:1.0"):
        self.ref, self.gates, self.notices = ref, [], []

    def gate(self, text, job_id, nonce, deal_id=None):
        self.gates.append((text, job_id, nonce))
        return self.ref

    def notice(self, text, deal_id=None):
        self.notices.append(text)
        return True


def plans(_child_id):
    plan = Plan(id="p1", from_="2026-09-01", plan_parts=[PlanPart(session_bookings=[
        SessionBooking(session_id="nf-am", day="MONDAY")])])
    return SimpleNamespace(plans=[plan])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = mock.patch.dict(os.environ, {"PLAN_CHANGE_STORE_PATH": os.path.join(self.tmp.name, "pc.sqlite3"),
                                           "PLAN_UPDATE_STORE_PATH": os.path.join(self.tmp.name, "pu.sqlite3"),
                                           "PLAN_UPDATE_MODE": "dry"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.proposed = []
        self.click_hub = FakeHub()                          # the click's status writer
        writer = mock.patch.object(approval, "_writer", return_value=self.click_hub)
        writer.start()
        self.addCleanup(writer.stop)

    def propose(self, request, **_):
        self.proposed.append(request)
        return plan_update.Proposal("upd-1", request.child_id, request.effective_date.isoformat(), None, "p1",
                                    1200.0, 1500.5, {}, warnings=[], notes=["rounding adjustments not carried"])

    def run_worker(self, hub=None, notifier=None, propose=None):
        self.notifier = notifier or FakeNotifier()
        Worker(hub or FakeHub(), self.notifier, propose=propose or self.propose, plans_reader=plans,
               catalogue=lambda: CATALOGUE, today=TODAY).run_once()

    def job(self, kind="change_of_hours"):
        return next(j for j in store.jobs(store.ACTIVE + (store.HELD, store.REJECTED)) if j.kind == kind)


class WebhookTests(Base):
    def test_queued_then_already_queued_and_bad_input(self):
        data, code = web.handle({"dealId": DEAL})
        self.assertEqual((code, data["outcome"]), (200, "queued"))
        self.assertEqual(web.handle({"dealId": int(DEAL)})[0]["outcome"], "already_queued")
        self.assertEqual(web.handle({"dealId": DEAL, "kind": "funding_reconfirmation"})[0]["outcome"], "queued")
        self.assertEqual(web.handle({"dealId": DEAL, "kind": "other"})[1], 400)
        self.assertEqual(web.handle({"dealId": "12a"})[1], 400)
        with mock.patch.dict(os.environ, {"PLAN_UPDATE_MODE": "off"}):
            self.assertEqual(web.handle({"dealId": "888"})[0]["outcome"], "refused_mode_off")
        self.assertEqual(len(store.jobs()), 2)


class WorkerTests(Base):
    def test_approved_change_is_previewed_and_posted(self):
        store.enqueue(DEAL, "change_of_hours")
        hub = FakeHub()
        self.run_worker(hub)
        job = self.job()
        self.assertEqual((job.status, job.update_id, job.slack_ref), (store.AWAITING_APPROVAL, "upd-1", "C1:1.0"))
        self.assertEqual(hub.statuses, [(DEAL, "pending", "")])
        self.assertEqual([(s.session_id, s.day) for s in self.proposed[0].sessions],
                         [("nf-day", "MONDAY"), ("nf-am", "TUESDAY")])
        text, job_id, nonce = self.notifier.gates[0]
        self.assertEqual((job_id, nonce), (job.id, job.approval_nonce))
        for part in ("Alice Smith", "*From 04/01/2027 (no end date)*", "- Monday: Morning -> Full Day",
                     "- Tuesday: None -> Morning", "- Wednesday: None -> None",
                     "Monthly estimate: £1,200.00 -> £1,500.50", "rounding adjustments"):
            self.assertIn(part, text)

    def test_later_plans_are_sent_to_propose_and_listed_in_the_approval(self):
        def two_plans(_child_id):
            now = Plan(id="p1", from_="2026-09-01", to="2027-04-01", plan_parts=[PlanPart(session_bookings=[
                SessionBooking(session_id="nf-am", day="MONDAY")])])
            later = Plan(id="p2", from_="2027-04-01", plan_parts=[PlanPart(session_bookings=[
                SessionBooking(session_id="nf-pm", day="FRIDAY")])])
            return SimpleNamespace(plans=[now, later])

        def propose(request, **_):
            self.proposed.append(request)
            return plan_update.Proposal("upd-1", request.child_id, "2027-01-04", "2027-04-01", "p1", 1200.0, 1500.5,
                                        {}, later=[{"planId": "p2", "from": "2027-04-01", "to": None,
                                                    "oldEstimate": 900.0, "newEstimate": 1100.0}])
        store.enqueue(DEAL, "change_of_hours")
        self.notifier = FakeNotifier()
        Worker(FakeHub(), self.notifier, propose=propose, plans_reader=two_plans, catalogue=lambda: CATALOGUE,
               today=TODAY).run_once()
        self.assertEqual(self.job().status, store.AWAITING_APPROVAL)
        self.assertEqual([(i.plan_id, [(c.session_id, c.day) for c in i.sessions]) for i in self.proposed[0].later],
                         [("p2", [("nf-day", "MONDAY"), ("nf-am", "TUESDAY")])])
        text = self.notifier.gates[0][0]
        for part in ("*From 04/01/2027 to 31/03/2027*", "*Later period: From 01/04/2027 (no end date)*",
                     "- Friday: Afternoon -> None", "Monthly estimate: £900.00 -> £1,100.00",
                     "every later period included"):
            self.assertIn(part, text)
        first, later = text.split("Later period")
        self.assertIn("- Monday: Morning -> Full Day", first)
        self.assertIn("- Monday: None -> Full Day", later)

    def test_in_place_change_is_described_in_the_approval(self):
        from actions.plan_change import messages
        change = SimpleNamespace(data={"start_date": "2027-04-01", "days": {"MONDAY": "full_day"},
                                       "old_days": {"MONDAY": "morning+afternoon"}})
        proposal = plan_update.Proposal("u", CHILD, "2027-04-01", None, "p2", 900.0, 1100.0, {},
                                        later=[{"planId": "p2", "from": "2027-04-01", "to": None,
                                                "oldEstimate": 900.0, "newEstimate": 1100.0}])
        text = messages.gate_text("Alice Smith", DEAL, change, proposal)
        self.assertIn("*From 01/04/2027 (no end date)*", text)
        self.assertIn("- Monday: Morning + Afternoon -> Full Day", text)
        self.assertIn("Monthly estimate: £900.00 -> £1,100.00", text)
        self.assertNotIn("Later period", text)

    def test_holds_post_a_notice_and_never_preview(self):
        cases = [
            ("not_approved", "change_of_hours", deal(change_of_hours_approval="No")),
            ("not_requested", "change_of_hours", deal(change_of_hours="No")),
            ("start_date_past", "change_of_hours", deal(change_of_hours_start_date="2026-12-01")),
            ("adhoc_deal", "change_of_hours", deal(dealstage="s_adhoc")),
            ("not_approved", "funding_reconfirmation",
             deal(funding_reconfirmation_received="Yes", funding_reconfirmation_new_grace_period_end="2027-08-31",
                  grace_period_end_date="2027-03-31", funding_reconfirmation_new_end_date="2027-07-31",
                  funding_reconfirmation_approval="Pending")),
        ]
        for number, (code, kind, d) in enumerate(cases, start=1):
            with self.subTest(code):
                job_deal = str(number)
                store.enqueue(job_deal, kind)
                hub = FakeHub(d)
                self.run_worker(hub)
                self.assertEqual(hub.statuses, [])          # holds before the approval leave the deal status alone
                job = next(j for j in store.jobs((store.HELD,)) if j.deal_id == job_deal)
                self.assertEqual(job.hold_code, code)
                self.assertIn("Alice Smith" if code != "adhoc_deal" else "deal", self.notifier.notices[0])
                self.assertEqual(self.notifier.gates, [])
        self.assertEqual(self.proposed, [])

    def test_preview_error_deal_read_error_and_slack_failure_hold(self):
        def refuse(request, **_):
            raise plan_update.PlanUpdateError("later_plan_keeps_old_days", "x")
        store.enqueue("1", "change_of_hours")
        self.run_worker(propose=refuse)
        self.assertEqual(self.job().hold_code, "later_plan_keeps_old_days")
        store.enqueue("2", "change_of_hours")
        self.run_worker(FakeHub(error=RuntimeError("boom")))
        self.assertEqual(store.jobs((store.HELD,))[-1].hold_code, "deal_read_failed")
        store.enqueue("3", "change_of_hours")
        self.run_worker(notifier=FakeNotifier(ref=None))
        held = [j for j in store.jobs((store.HELD,)) if j.deal_id == "3"][0]
        self.assertEqual((held.hold_code, held.approval_nonce), ("slack_post_failed", None))

    def test_held_job_does_not_block_a_new_webhook(self):
        store.enqueue(DEAL, "change_of_hours")
        self.run_worker(FakeHub(deal(change_of_hours_approval="No")))
        self.assertEqual(store.enqueue(DEAL, "change_of_hours")[0], store.CREATED)


class ClickTests(Base):
    def posted(self):
        store.enqueue(DEAL, "change_of_hours")
        self.run_worker()
        return self.job()

    def test_approve_once_with_the_right_nonce(self):
        job = self.posted()
        value = approval.button_value(job.id, job.approval_nonce)
        with mock.patch.object(plan_update, "approve", return_value=True) as approve:
            self.assertEqual(approval.handle_click(slack.ACTION_PLAN_CHANGE_APPROVE, f"{job.id}:old", "U1"),
                             approval.MSG_STALE)
            self.assertEqual(approval.handle_click(slack.ACTION_PLAN_CHANGE_APPROVE, value, "U1"),
                             approval.MSG_APPROVED)
            self.assertEqual(approval.handle_click(slack.ACTION_PLAN_CHANGE_APPROVE, value, "U1"),
                             approval.MSG_HANDLED)
        approve.assert_called_once_with("upd-1", "U1")
        self.assertEqual(self.job().status, store.APPROVED)

    def test_expired_preview_holds_and_reject_rejects_both(self):
        job = self.posted()
        with mock.patch.object(plan_update, "approve", return_value=False):
            self.assertEqual(approval.handle_click(slack.ACTION_PLAN_CHANGE_APPROVE,
                                                   approval.button_value(job.id, job.approval_nonce), "u"),
                             approval.MSG_EXPIRED)
        self.assertEqual((self.job().status, self.job().hold_code), (store.HELD, "preview_missing"))  # fake saves no row
        store.enqueue("2", "change_of_hours")
        self.run_worker()
        job2 = [j for j in store.jobs() if j.deal_id == "2"][0]
        with mock.patch.object(plan_update, "reject", return_value=True) as reject:
            self.assertEqual(approval.handle_click(slack.ACTION_PLAN_CHANGE_REJECT,
                                                   approval.button_value(job2.id, job2.approval_nonce), "u"),
                             approval.MSG_REJECTED)
        reject.assert_called_once_with("upd-1", "u")
        self.assertEqual(self.click_hub.statuses, [(DEAL, "needs_attention", "preview_missing"),
                                                   ("2", "needs_attention", "rejected")])

    def test_status_write_failure_does_not_change_the_click_answer(self):
        job = self.posted()
        self.click_hub.write_error = RuntimeError("hubspot down")
        with mock.patch.object(plan_update, "reject", return_value=True), \
                mock.patch.object(slack, "post_notice") as notice:
            self.assertEqual(approval.handle_click(slack.ACTION_PLAN_CHANGE_REJECT,
                                                   approval.button_value(job.id, job.approval_nonce), "u"),
                             approval.MSG_REJECTED)
        self.assertIn("Set it by hand", notice.call_args[0][0])
        self.assertEqual(self.job().status, store.REJECTED)


class SafetyTests(Base):
    def test_active_jobs_block_a_second_enqueue(self):
        store.enqueue(DEAL, "change_of_hours")
        self.run_worker()
        job = self.job()
        with mock.patch.object(plan_update, "approve", return_value=True):
            approval.handle_click(slack.ACTION_PLAN_CHANGE_APPROVE, approval.button_value(job.id, job.approval_nonce),
                                  "U1")
        self.assertEqual(store.enqueue(DEAL, "change_of_hours")[0], store.ALREADY_ACTIVE)

    def test_approve_raising_holds_the_job(self):
        store.enqueue(DEAL, "change_of_hours")
        self.run_worker()
        job = self.job()
        with mock.patch.object(plan_update, "approve", side_effect=RuntimeError("db")):
            text = approval.handle_click(slack.ACTION_PLAN_CHANGE_APPROVE,
                                         approval.button_value(job.id, job.approval_nonce), "U1")
        self.assertEqual(text, approval.MSG_EXPIRED)
        self.assertEqual((self.job().status, self.job().hold_code), (store.HELD, "preview_missing"))

    def test_garbage_click_values(self):
        for value in (None, "", "nope", "nope:x", ":"):
            self.assertEqual(approval.handle_click(slack.ACTION_PLAN_CHANGE_APPROVE, value, "U1"),
                             approval.MSG_UNKNOWN)

    def test_second_run_while_locked_does_nothing(self):
        import fcntl
        store.enqueue(DEAL, "change_of_hours")
        lock_path = store.store_path().with_name("plan_changes.lock")
        with open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.run_worker()
        self.assertEqual((self.job().status, self.proposed), (store.WAITING, []))

    def test_error_after_posting_holds_the_fresh_job(self):
        class Boom(FakeNotifier):
            def gate(self, *a, **_k):
                raise RuntimeError("slack")
        store.enqueue(DEAL, "change_of_hours")
        self.run_worker(notifier=Boom())
        self.assertEqual((self.job().status, self.job().hold_code), (store.HELD, "preview_failed"))

    def test_plan_update_off_is_its_own_hold(self):
        def off(request, **_):
            raise plan_update.PlanUpdateRefused("PLAN_UPDATE_MODE is off")
        store.enqueue(DEAL, "change_of_hours")
        self.run_worker(propose=off)
        self.assertEqual(self.job().hold_code, "plan_update_off")
        self.assertIn("Alice Smith", self.notifier.notices[0])


class SlackRouteTests(Base):
    SECRET = "test-signing-secret"

    def test_a_signed_approve_reaches_the_job(self):
        import server
        store.enqueue(DEAL, "change_of_hours")
        self.run_worker()
        job = self.job()
        payload = {"type": "block_actions", "user": {"id": "U1"}, "response_url": "https://hooks.invalid/x",
                   "actions": [{"action_id": slack.ACTION_PLAN_CHANGE_APPROVE,
                                "value": f"{job.id}:{job.approval_nonce}"}]}
        body = urlencode({"payload": json.dumps(payload)})
        stamp = str(int(time.time()))
        digest = hmac.new(self.SECRET.encode(), f"v0:{stamp}:{body}".encode(), hashlib.sha256).hexdigest()
        with mock.patch.dict(os.environ, {"SLACK_SIGNING_SECRET": self.SECRET}), \
                mock.patch.object(slack, "update_message"), \
                mock.patch.object(plan_update, "approve", return_value=True):
            response = server.app.test_client().post("/slack/interactivity", data=body, headers={
                "X-Slack-Request-Timestamp": stamp, "X-Slack-Signature": f"v0={digest}",
                "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.job().status, store.APPROVED)


if __name__ == "__main__":
    unittest.main()
