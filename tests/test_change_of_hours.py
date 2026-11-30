"""change_of_hours: HubSpot-approved new days -> plan_update preview -> Slack approval -> commit. Fakes only."""

import os
import tempfile
import unittest
from datetime import date
from unittest import mock

from tests import fast_sqlite
from tests.test_plan_update import CHILD, NEXT, S_FULL, S_MORN, TODAY, FakeFamly, plan_node

from actions.change_of_hours import approval, runner, store
from actions.change_of_hours import web as coh_web
from actions.plan_update import runner as pu
from actions.plan_update import store as pu_store
from integrations import slack

fast_sqlite.install()

DEAL = "40000000001"
CATALOGUE = {"institutions": {
    "HDX": {"non_funded": {"morning": S_MORN, "afternoon": "sess-aft", "full_day": S_FULL},
            "funded": {"neither": {"morning": "f-morn", "afternoon": "f-aft", "full_day": "f-full"}}}}}
LIVE = pu.Settings(mode="live", commit_enabled=True, allowed_child_ids=frozenset({CHILD}))


def deal(**over):
    props = {"change_of_hours_approval": "Yes", "change_of_hours_start_date": "2027-01-04", "famly_childid": CHILD,
             "monday__change_of_hours_": "Full Day", "tuesday__change_of_hours_": "None",
             "wednesday__change_of_hours_": "None", "thursday__change_of_hours_": "Morning",
             "friday__change_of_hours_": "None", "saturday__change_of_hours_": None}
    props.update(over)
    return props


class FakeHubSpot:
    def __init__(self, props):
        self.props, self.reads = props, 0

    def get_change_of_hours_deal(self, deal_id):
        self.reads += 1
        return dict(self.props)


class FakeNotifier:
    def __init__(self):
        self.gates, self.notices = [], []

    def gate(self, text, value):
        self.gates.append((text, value))
        return "C1:1"

    def notice(self, text):
        self.notices.append(text)


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {
            "PLAN_UPDATE_STORE_PATH": os.path.join(tmp.name, "u.sqlite3"),
            "CHANGE_OF_HOURS_STORE_PATH": os.path.join(tmp.name, "c.sqlite3"),
            "CHANGE_OF_HOURS_MODE": "live", "HUBSPOT_PORTAL_ID": ""})
        env.start()
        self.addCleanup(env.stop)
        self.famly = FakeFamly([plan_node()])
        self.hubspot = FakeHubSpot(deal())
        self.notifier = FakeNotifier()
        self.settings = LIVE

    def worker(self, today=TODAY):
        return runner.Worker(self.hubspot, self.notifier, reader=self.famly.reader, client=self.famly,
                             catalogue_loader=lambda: CATALOGUE, update_settings=lambda: self.settings, today=today)

    def queued(self):
        return store.enqueue(DEAL, source="test")[1]

    def previewed(self):
        job = self.queued()
        self.worker().run_once()
        return store.get(job.id)

    def click(self, job, action=slack.ACTION_COH_APPROVE, nonce=None):
        return approval.handle_click(action, f"{job.id}:{nonce or job.approval_nonce}", "drew")


class InputTests(unittest.TestCase):
    def code(self, **over):
        with self.assertRaises(runner.Hold) as ctx:
            runner.read_inputs(deal(**over))
        return ctx.exception.code

    def test_deal_properties_become_days(self):
        inputs = runner.read_inputs(deal(saturday__change_of_hours_="Morning"))
        self.assertEqual((inputs.child_id, inputs.start), (CHILD, date(2027, 1, 4)))
        self.assertEqual(inputs.slots, {"MONDAY": "full_day", "THURSDAY": "morning", "SATURDAY": "morning"})
        # HubSpot may send a date as epoch ms at midnight UTC
        self.assertEqual(runner.read_inputs(deal(change_of_hours_start_date="1799020800000")).start, date(2027, 1, 4))

    def test_missing_or_unknown_inputs_hold(self):
        self.assertEqual(self.code(change_of_hours_approval="No"), "not_approved")
        self.assertEqual(self.code(change_of_hours_approval=None), "not_approved")
        self.assertEqual(self.code(famly_childid=""), "child_id_missing")
        self.assertEqual(self.code(change_of_hours_start_date=None), "start_date_missing")
        self.assertEqual(self.code(change_of_hours_start_date="soon"), "start_date_bad")
        self.assertEqual(self.code(change_of_hours_start_date="1799024400000"), "start_date_bad")  # 01:00 UTC
        self.assertEqual(self.code(tuesday__change_of_hours_=""), "day_missing")   # blank weekday is not "None"
        self.assertEqual(self.code(monday__change_of_hours_="Evening"), "day_value_unknown")
        self.assertEqual(self.code(monday__change_of_hours_="None", thursday__change_of_hours_="None"), "no_days")

    def test_session_family_must_be_exactly_one_catalogue_branch(self):
        label, _ = runner.session_family({S_FULL}, CATALOGUE)
        self.assertEqual(label, "HDX/non_funded")
        for ids, code in (({S_FULL, "f-full"}, "session_family_unknown"), ({"other"}, "session_family_unknown"),
                          (set(), "plan_has_no_sessions")):
            with self.assertRaises(runner.Hold) as ctx:
                runner.session_family(ids, CATALOGUE)
            self.assertEqual(ctx.exception.code, code)
        twice = {"institutions": {"A": {"non_funded": {"full_day": S_FULL}}, "B": {"non_funded": {"full_day": S_FULL}}}}
        with self.assertRaises(runner.Hold) as ctx:
            runner.session_family({S_FULL}, twice)
        self.assertEqual(ctx.exception.code, "session_family_ambiguous")


class FlowTests(Case):
    def test_preview_posts_approval_and_writes_nothing(self):
        job = self.previewed()
        self.assertEqual(job.status, store.AWAITING_APPROVAL)
        self.assertEqual((job.child_id, job.effective_date, job.slack_ref), (CHILD, "2027-01-04", "C1:1"))
        self.assertEqual(self.famly.writes, [])
        body = pu_store.get(job.update_id).body["plan"]
        self.assertEqual([(b["sessionId"], b["day"]) for b in body["planParts"][0]["sessionBookings"]],
                         [(S_FULL, "MONDAY"), (S_MORN, "THURSDAY")])
        self.assertEqual((body["from"], body["to"]), ("2027-01-04", "2027-08-01"))
        text, value = self.notifier.gates[0]
        self.assertEqual(value, f"{job.id}:{job.approval_nonce}")
        self.assertIn("Now: Monday Full Day, Tuesday Full Day", text)
        self.assertIn("New: Monday Full Day, Thursday Morning", text)
        self.assertIn("04/01/2027", text)

    def test_approve_then_commit_writes_once(self):
        job = self.previewed()
        self.assertEqual(self.click(job), approval.MSG_APPROVED)
        self.assertEqual(self.click(job), approval.MSG_HANDLED)           # double click does nothing
        self.assertEqual(self.worker().run_once()["committed"], 1)
        self.assertEqual(store.get(job.id).status, store.DONE)
        self.assertEqual(len(self.famly.writes), 1)
        self.assertEqual(self.famly.nodes[0]["to"], "2027-01-04")          # old plan ends (exclusive) on the date
        self.worker().run_once()
        self.assertEqual(len(self.famly.writes), 1)                        # never written twice

    def test_reject_and_stale_nonce_write_nothing(self):
        job = self.previewed()
        self.assertEqual(self.click(job, nonce="old"), approval.MSG_STALE)
        self.assertEqual(self.click(job, slack.ACTION_COH_REJECT), approval.MSG_REJECTED)
        self.worker().run_once()
        self.assertEqual(store.get(job.id).status, store.REJECTED)
        self.assertEqual(pu_store.get(job.update_id).status, pu_store.REJECTED)
        self.assertEqual(self.famly.writes, [])


class WriteGuardTests(Case):
    def approved(self):
        job = self.previewed()
        self.click(job)
        return job

    def test_deal_changed_after_preview_holds(self):
        for change in ({"thursday__change_of_hours_": "Afternoon"}, {"change_of_hours_start_date": "2027-01-11"},
                       {"change_of_hours_approval": "No"}):
            with self.subTest(change=change):
                store_job = self.approved()
                self.hubspot.props = deal(**change)
                self.worker().run_once()
                got = store.get(store_job.id)
                self.assertEqual(got.status, store.HELD)
                self.assertIn(got.hold_code, ("deal_changed_since_preview", "not_approved"))
                self.assertEqual(self.famly.writes, [])
                self.hubspot.props = deal()

    def test_plan_update_guards_still_apply(self):
        for settings in (pu.Settings(mode="dry", commit_enabled=True, allowed_child_ids=frozenset({CHILD})),
                         pu.Settings(mode="live", commit_enabled=False, allowed_child_ids=frozenset({CHILD})),
                         pu.Settings(mode="live", commit_enabled=True, allowed_child_ids=frozenset())):
            with self.subTest(settings=settings):
                self.settings = LIVE
                job = self.approved()
                self.settings = settings
                self.worker().run_once()
                self.assertEqual((store.get(job.id).status, store.get(job.id).hold_code), (store.HELD, "write_refused"))
                self.assertEqual(self.famly.writes, [])

    def test_date_passed_before_commit_is_refused(self):
        job = self.approved()
        self.worker(today=date(2027, 1, 5)).run_once()
        self.assertEqual(store.get(job.id).status, store.HELD)
        self.assertEqual(self.famly.writes, [])

    def test_famly_plans_changed_since_preview_is_refused(self):
        job = self.approved()
        self.famly.nodes[0]["version"] += 1
        self.worker().run_once()
        self.assertEqual(store.get(job.id).hold_code, "write_refused")
        self.assertEqual(self.famly.writes, [])

    def test_read_back_mismatch_is_needs_attention_and_not_retried(self):
        self.famly.trims = False
        job = self.approved()
        self.worker().run_once()
        self.assertEqual(store.get(job.id).status, store.NEEDS_ATTENTION)
        self.worker().run_once()
        self.assertEqual(len(self.famly.writes), 1)
        self.assertIn("nothing will be retried", self.notifier.notices[-1])

    def test_expired_preview_cannot_be_approved(self):
        job = self.previewed()
        with mock.patch.object(pu_store, "TTL_HOURS", -1):
            self.assertEqual(self.click(job), approval.MSG_EXPIRED)
        self.worker().run_once()
        self.assertEqual(store.get(job.id).status, store.HELD)
        self.assertEqual(self.famly.writes, [])


class HoldTests(Case):
    def held_code(self, props=None, nodes=None):
        self.hubspot.props = deal(**(props or {}))
        self.famly.nodes = nodes or [plan_node()]
        job = self.previewed()
        self.assertEqual(job.status, store.HELD)
        return job.hold_code

    def test_preview_holds_and_never_writes(self):
        split = [plan_node(end="2027-02-01"), plan_node(NEXT, start="2027-02-01", end="2027-08-01")]
        self.assertEqual(self.held_code(nodes=split), "later_plan_keeps_old_days")
        self.assertEqual(self.held_code({"change_of_hours_start_date": "2026-11-30"}), "date_in_past")
        self.assertEqual(self.held_code(nodes=[plan_node(start="2027-01-04")]), "date_not_after_plan_start")
        self.assertEqual(self.held_code({"change_of_hours_start_date": "2027-09-06"}), "no_plan_in_force")
        self.assertEqual(self.held_code({"thursday__change_of_hours_": "Afternoon"}), "unknown_session")
        odd = plan_node()
        odd["planParts"][0]["sessionBookings"] = [{"sessionId": "sess-x", "day": "MONDAY", "fundable": True}]
        self.assertEqual(self.held_code(nodes=[odd]), "session_family_unknown")
        self.assertEqual(self.held_code({"change_of_hours_approval": "No"}), "not_approved")
        self.assertEqual(self.famly.writes, [])
        self.assertEqual(len(self.notifier.notices), 7)
        self.assertEqual(self.notifier.gates, [])


class ModeAndWebTests(Case):
    def test_dry_mode_previews_and_never_commits(self):
        with mock.patch.dict(os.environ, {"CHANGE_OF_HOURS_MODE": "dry"}):
            self.settings = pu.Settings(mode="off")              # PLAN_UPDATE_MODE need not be on for a dry run
            job = self.previewed()
            self.assertEqual(job.status, store.DRY_DONE)
            self.assertEqual(self.notifier.gates, [])
            self.assertIn("DRY RUN", self.notifier.notices[0])
            self.assertEqual(self.famly.writes, [])

    def test_off_mode_does_nothing(self):
        job = self.queued()
        with mock.patch.dict(os.environ, {"CHANGE_OF_HOURS_MODE": "off"}):
            self.worker().run_once()
            self.assertEqual(coh_web.handle({"dealId": DEAL})[0]["outcome"], "refused_mode_off")
        self.assertEqual((store.get(job.id).status, self.hubspot.reads, self.famly.posts), (store.QUEUED, 0, []))

    def test_webhook_enqueues_once_per_deal(self):
        data, status = coh_web.handle({"dealId": DEAL})
        self.assertEqual((status, data["outcome"]), (200, "queued"))
        self.assertEqual(coh_web.handle({"dealId": int(DEAL)})[0]["outcome"], "already_queued")
        self.assertEqual(coh_web.handle({"dealId": "12a"})[1], 400)
        self.assertEqual(self.hubspot.reads, 0)

    def test_registered_with_router_and_slack(self):
        import web_registry
        self.assertIs(web_registry.get_handler("change_of_hours_enqueue"), coh_web.handle)
        job = self.previewed()
        self.assertEqual(web_registry.handle_slack_click(slack.ACTION_COH_APPROVE, f"{job.id}:{job.approval_nonce}",
                                                         "drew"), approval.MSG_APPROVED)


if __name__ == "__main__":
    unittest.main()
