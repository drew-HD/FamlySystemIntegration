"""plan_update: a new plan from a date, copied from the plan in force. Fake ids, fake Famly throughout."""

import copy
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from tests import fast_sqlite

from actions.plan_update import runner as pu
from actions.plan_update import store
from actions.plan_update import web as pu_web
from actions.read_child_plans.runner import ChildPlansResult, SessionRef, parse_plan

fast_sqlite.install()

CHILD, OLD, NEXT, NEW = "child-0001", "plan-0001", "plan-0002", "plan-0009"
S_FULL, S_MORN = "sess-full", "sess-morn"
TODAY = date(2026, 12, 1)
EFFECTIVE = date(2027, 1, 4)


def plan_node(plan_id=OLD, start="2026-09-01", end="2027-08-01", days=("MONDAY", "TUESDAY"), **over):
    node = {
        "id": plan_id, "version": 3, "childId": CHILD, "pricingGroupId": None, "ruleGroupId": "rule-1",
        "from": start, "to": end, "note": "Auto-rounded", "monthlyEstimate": 800.0, "termTimeOnly": False,
        "publicFundingSettings": {"method": "ASSISTED", "hours": 15, "minutes": None, "grantIds": [],
                                  "fundingTypeIds": ["ft-1"], "maxFundedMinutes": 600},
        "planParts": [{
            "planPartId": "part-0001", "ordering": 0, "attendanceScheduleId": "sched-1", "billingProfileId": "bp-1",
            "termTimeOnly": False, "billing": {"id": "ANNUALIZED_V2", "title": "A", "weeksOfCare": 51, "invoices": 12},
            "discounts": [{"id": "disc-1"}], "productBookings": [], "chargeRuleExemptions": [],
            "totalAdjustments": [{"pricingGroupId": "pg-1", "adjustment": -0.03}],
            "sessionBookings": [{"sessionId": S_FULL, "day": d, "fundable": True} for d in days]}],
    }
    node.update(over)
    return node


def result(*nodes):
    return ChildPlansResult(child_id=CHILD, plans=[parse_plan(n) for n in nodes],
                            sessions=[SessionRef(id=S_FULL), SessionRef(id=S_MORN)])


class FakeFamly:
    """Plays the plans endpoint: echoes a preview, and on a real write ends the old plan as Famly does."""

    def __init__(self, nodes, *, trims=True, fail_write=False):
        self.nodes = [copy.deepcopy(n) for n in nodes]
        self.posts, self.trims, self.fail_write = [], trims, fail_write

    def reader(self, child_id):
        return result(*self.nodes)

    def post(self, path, params=None, json_body=None):
        self.posts.append((path, dict(params or {}), copy.deepcopy(json_body)))
        plan = copy.deepcopy(json_body["plan"])
        plan["monthlyEstimate"] = 950.0
        if params.get("preview") == "false":
            if self.fail_write:
                raise RuntimeError("boom")
            plan["id"], plan["version"] = NEW, 1
            for node in self.nodes:
                if self.trims and node["from"] < plan["from"] and (node["to"] is None or node["to"] > plan["from"]):
                    node["to"] = plan["from"]
                    node["version"] += 1
            self.nodes.append(plan)
        return {"plan": plan}

    @property
    def writes(self):
        return [p for p in self.posts if p[1]["preview"] == "false"]


LIVE = pu.Settings(mode="live", commit_enabled=True, allowed_child_ids=frozenset({CHILD}))
DRY = pu.Settings(mode="dry")


def request(**over):
    values = {"child_id": CHILD, "effective_date": EFFECTIVE,
              "sessions": [pu.SessionChoice(S_FULL, "MONDAY"), pu.SessionChoice(S_MORN, "THURSDAY")]}
    values.update(over)
    return pu.UpdateRequest(**values)


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"PLAN_UPDATE_STORE_PATH": os.path.join(self.tmp.name, "u.sqlite3")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def propose(self, famly, settings=LIVE, **over):
        return pu.propose(request(**over), settings=settings, reader=famly.reader, client=famly, today=TODAY)

    def approved(self, famly, **over):
        proposal = self.propose(famly, **over)
        self.assertTrue(pu.approve(proposal.update_id, "drew"))
        return proposal

    def commit(self, famly, update_id, settings=LIVE, confirm=True, today=TODAY):
        return pu.commit(update_id, confirm=confirm, settings=settings, reader=famly.reader, client=famly,
                         today=today)


class BodyTests(StoreCase):
    def test_new_plan_copies_the_plan_in_force_with_only_the_days_changed(self):
        famly = FakeFamly([plan_node()])
        proposal = self.propose(famly, settings=DRY)
        plan = proposal.body["plan"]
        self.assertEqual((plan["id"], plan["childId"], plan["from"], plan["to"]), ("", CHILD, "2027-01-04", "2027-08-01"))
        part = plan["planParts"][0]
        self.assertNotEqual(part["planPartId"], "part-0001")
        self.assertEqual([(b["sessionId"], b["day"], b["fundable"]) for b in part["sessionBookings"]],
                         [(S_FULL, "MONDAY", True), (S_MORN, "THURSDAY", None)])
        self.assertEqual(part["discounts"], [{"id": "disc-1"}])
        self.assertEqual(part["totalAdjustments"], [])            # old rounding never carried
        self.assertTrue(proposal.notes)
        self.assertEqual(plan["publicFundingSettings"]["hours"], 15)
        self.assertEqual((proposal.old_estimate, proposal.new_estimate), (800.0, 950.0))
        self.assertEqual([p[1]["preview"] for p in famly.posts], ["true"])   # dry: preview only
        self.assertNotIn("oldPlanId", famly.posts[0][1])

    def test_funding_change_keeps_days_and_other_settings(self):
        famly = FakeFamly([plan_node()])
        proposal = self.propose(famly, sessions=None, funding=pu.FundingChange(hours=30, funding_type_ids=["ft-2"]))
        settings = proposal.body["plan"]["publicFundingSettings"]
        self.assertEqual((settings["method"], settings["hours"], settings["fundingTypeIds"], settings["maxFundedMinutes"]),
                         ("ASSISTED", 30, ["ft-2"], 600))
        self.assertEqual([b["day"] for b in proposal.body["plan"]["planParts"][0]["sessionBookings"]],
                         ["MONDAY", "TUESDAY"])

    def test_funding_moved_earlier_ends_the_new_plan_where_the_next_plan_starts(self):
        famly = FakeFamly([plan_node(end="2027-02-01"), plan_node(NEXT, start="2027-02-01", end="2027-08-01")])
        proposal = self.propose(famly, sessions=None, funding=pu.FundingChange(hours=15))
        self.assertEqual(proposal.new_to, "2027-02-01")             # exclusive: meets the next plan, no overlap

    def test_open_ended_plan_stays_open_ended(self):
        famly = FakeFamly([plan_node(end=None)])
        self.assertIsNone(self.propose(famly).body["plan"]["to"])


class DateAndInputErrorTests(StoreCase):
    def assertCode(self, code, famly, **over):
        with self.assertRaises(pu.PlanUpdateError) as caught:
            self.propose(famly, **over)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(famly.posts, [])                              # nothing sent to Famly

    def test_date_errors(self):
        self.assertCode("date_in_past", FakeFamly([plan_node()]), effective_date=TODAY - timedelta(days=1))
        self.assertCode("date_not_after_plan_start", FakeFamly([plan_node(start="2027-01-04")]))
        # `to` is exclusive: a plan ending 2027-01-04 does not cover that day
        self.assertCode("no_plan_in_force", FakeFamly([plan_node(end="2027-01-04")]))
        self.assertCode("several_plans_in_force", FakeFamly([plan_node(), plan_node(NEXT, start="2026-12-01")]))

    def test_new_days_refused_when_a_later_plan_would_keep_the_old_days(self):
        self.assertCode("later_plan_keeps_old_days",
                        FakeFamly([plan_node(end="2027-02-01"), plan_node(NEXT, start="2027-02-01")]))

    def test_session_errors(self):
        famly = FakeFamly([plan_node()])
        self.assertCode("unknown_session", famly, sessions=[pu.SessionChoice("sess-nope", "MONDAY")])
        self.assertCode("bad_day", famly, sessions=[pu.SessionChoice(S_FULL, "MON")])
        self.assertCode("duplicate_session", famly, sessions=[pu.SessionChoice(S_FULL, "MONDAY")] * 2)
        self.assertCode("no_sessions", famly, sessions=[])
        self.assertCode("nothing_to_change", famly, sessions=None)

    def test_funding_errors(self):
        self.assertCode("bad_funded_hours", FakeFamly([plan_node()]), funding=pu.FundingChange(hours=31))
        self.assertCode("bad_funded_hours", FakeFamly([plan_node()]), funding=pu.FundingChange(hours=-1))
        self.assertCode("funding_method_missing", FakeFamly([plan_node(publicFundingSettings=None)]),
                        sessions=None, funding=pu.FundingChange(hours=15))

    def test_several_plan_parts_refused(self):
        node = plan_node()
        node["planParts"].append(dict(node["planParts"][0], planPartId="part-0002"))
        self.assertCode("several_plan_parts", FakeFamly([node]))

    def test_mode_off_refuses_before_reading(self):
        famly = FakeFamly([plan_node()])
        with self.assertRaises(pu.PlanUpdateRefused):
            self.propose(famly, settings=pu.Settings())
        self.assertEqual(famly.posts, [])


class CommitGuardTests(StoreCase):
    def assertRefused(self, famly, update_id, **kwargs):
        before = len(famly.posts)
        with self.assertRaises(pu.PlanUpdateRefused):
            self.commit(famly, update_id, **kwargs)
        self.assertEqual(len(famly.posts), before)                    # nothing sent

    def test_every_guard_refuses_without_sending(self):
        famly = FakeFamly([plan_node()])
        proposal = self.approved(famly)
        uid = proposal.update_id
        self.assertRefused(famly, uid, settings=DRY)
        self.assertRefused(famly, uid, settings=pu.Settings(mode="live", allowed_child_ids=frozenset({CHILD})))
        self.assertRefused(famly, uid, confirm=False)
        self.assertRefused(famly, uid, settings=pu.Settings(mode="live", commit_enabled=True,
                                                             allowed_child_ids=frozenset({"child-other"})))
        self.assertRefused(famly, uid, today=EFFECTIVE + timedelta(days=1))
        self.assertRefused(famly, "no-such-id")
        self.assertEqual(store.get(uid).status, store.APPROVED)       # still writable once the guards pass

    def test_wildcard_is_not_an_allow_list(self):
        with mock.patch.dict(os.environ, {"PLAN_UPDATE_MODE": "live", "COMMIT_ENABLED": "true",
                                          "PLAN_UPDATE_ALLOWED_CHILD_IDS": "*"}):
            settings = pu.Settings.from_env()
        self.assertEqual(settings.allowed_child_ids, frozenset())
        self.assertEqual(pu.Settings.from_env().mode, "off")          # default off

    def test_unapproved_rejected_and_expired_are_refused(self):
        famly = FakeFamly([plan_node()])
        pending = self.propose(famly)
        self.assertRefused(famly, pending.update_id)
        self.assertTrue(pu.reject(pending.update_id, "drew"))
        self.assertFalse(pu.approve(pending.update_id, "drew"))
        self.assertRefused(famly, pending.update_id)
        old = self.approved(famly)
        stale = (datetime.now(timezone.utc) - timedelta(hours=store.TTL_HOURS + 1)).isoformat()
        with store._connect() as c:
            c.execute("UPDATE plan_updates SET created_at = ? WHERE update_id = ?", (stale, old.update_id))
        self.assertRefused(famly, old.update_id)

    def test_plans_changed_since_preview_refused(self):
        famly = FakeFamly([plan_node()])
        proposal = self.approved(famly)
        famly.nodes[0]["version"] += 1                                # someone edited the plan in Famly
        self.assertRefused(famly, proposal.update_id)


class CommitTests(StoreCase):
    def test_commit_writes_once_and_reads_back(self):
        famly = FakeFamly([plan_node()])
        proposal = self.approved(famly)
        outcome = self.commit(famly, proposal.update_id)
        self.assertEqual((outcome.status, outcome.new_plan_id), (store.COMMITTED, NEW))
        self.assertEqual(len(famly.writes), 1)
        self.assertEqual(famly.writes[0][2], proposal.body)           # exactly what was previewed and approved
        self.assertEqual(famly.nodes[0]["to"], "2027-01-04")
        # a second click is refused, no second plan
        with self.assertRaises(pu.PlanUpdateRefused):
            self.commit(famly, proposal.update_id)
        self.assertEqual(len(famly.writes), 1)

    def test_old_plan_not_ended_is_needs_attention(self):
        famly = FakeFamly([plan_node()], trims=False)
        outcome = self.commit(famly, self.approved(famly).update_id)
        self.assertEqual(outcome.status, store.NEEDS_ATTENTION)
        self.assertIn("old plan ends", outcome.detail)

    def test_failed_write_is_recorded_and_never_retried(self):
        famly = FakeFamly([plan_node()], fail_write=True)
        proposal = self.approved(famly)
        self.assertEqual(self.commit(famly, proposal.update_id).status, store.FAILED)
        self.assertEqual(store.get(proposal.update_id).status, store.FAILED)
        with self.assertRaises(pu.PlanUpdateRefused):
            self.commit(famly, proposal.update_id)

    def test_store_holds_no_names(self):
        famly = FakeFamly([plan_node()])
        proposal = self.propose(famly)
        self.assertEqual(proposal.body["plan"]["note"], "Plan update from 2027-01-04")


class WebTests(StoreCase):
    def test_web_preview(self):
        famly = FakeFamly([plan_node()])
        self.assertEqual(pu_web.handle({"childId": CHILD}, settings=pu.Settings())[1], 403)
        data, status = pu_web.handle({"childId": CHILD, "effectiveDate": "04/01/2027"}, settings=DRY,
                                     reader=famly.reader, client=famly, today=TODAY)
        self.assertEqual((status, data["errors"]), (422, ["bad_effective_date"]))
        data, status = pu_web.handle(
            {"childId": CHILD, "effectiveDate": "2027-01-04", "sessions": [{"sessionId": S_MORN, "day": "friday"}]},
            settings=DRY, reader=famly.reader, client=famly, today=TODAY)
        self.assertEqual((status, data["new_estimate"]), (200, 950.0))
        self.assertNotIn("body", data)
        self.assertEqual(famly.writes, [])


if __name__ == "__main__":
    unittest.main()
