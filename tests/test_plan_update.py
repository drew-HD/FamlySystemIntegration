"""plan_update: a new plan from a date, copied from the plan in force. Fake ids, fake Famly throughout."""

import copy
import json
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

    def __init__(self, nodes, *, trims=True, fail_write=False, fail_put=(), ignore_put=False, move_put=False):
        self.nodes = [copy.deepcopy(n) for n in nodes]
        self.posts, self.trims, self.fail_write = [], trims, fail_write
        self.puts, self.fail_put, self.ignore_put, self.move_put = [], set(fail_put), ignore_put, move_put
        self.calls = []                                   # ("post"|"put", preview?, plan id) in order

    def request(self, method, path, params=None, json_body=None):
        """The plan editor's PUT /v2/plans/{id}: preview echoes the body; a save replaces the plan's parts."""
        assert method == "PUT"
        plan_id = path.rsplit("/", 1)[1]
        preview = (params or {}).get("preview") == "true"
        self.puts.append((plan_id, preview, copy.deepcopy(json_body)))
        self.calls.append(("put", preview, plan_id))
        plan = copy.deepcopy(json_body["plan"])
        plan["monthlyEstimate"] = 700.0
        if self.move_put:
            plan["from"] = "2027-03-01"
        if preview:
            return {"plan": plan}
        if plan_id in self.fail_put:
            raise RuntimeError("boom")
        if not self.ignore_put:
            node = next(n for n in self.nodes if n["id"] == plan_id)
            node["planParts"] = copy.deepcopy(plan["planParts"])
            node["version"] += 1
            node["id"] = plan["id"] = plan_id + "-saved"     # Famly gives a saved plan a new id (live, 2026-12-07)
        return {"plan": plan}

    def reader(self, child_id):
        return result(*self.nodes)

    def post(self, path, params=None, json_body=None):
        self.posts.append((path, dict(params or {}), copy.deepcopy(json_body)))
        self.calls.append(("post", params.get("preview") != "false", None))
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


LIVE = pu.Settings(mode="live", commit_enabled=True)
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
        self.assertCode("date_not_after_plan_start", FakeFamly([plan_node(start="2027-01-04")]), sessions=None,
                        funding=pu.FundingChange(hours=30))
        # `to` is exclusive: a plan ending 2027-01-04 does not cover that day
        self.assertCode("no_plan_in_force", FakeFamly([plan_node(end="2027-01-04")]))
        self.assertCode("several_plans_in_force", FakeFamly([plan_node(), plan_node(NEXT, start="2026-12-01")]))

    def test_new_days_refused_when_the_request_leaves_out_a_later_plan(self):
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
        self.assertRefused(famly, uid, settings=pu.Settings(mode="live"))      # COMMIT_ENABLED not true
        self.assertRefused(famly, uid, confirm=False)
        self.assertRefused(famly, uid, today=EFFECTIVE + timedelta(days=1))
        self.assertRefused(famly, "no-such-id")
        self.assertEqual(store.get(uid).status, store.APPROVED)       # still writable once the guards pass

    def test_settings_have_no_allow_list_and_default_off(self):
        with mock.patch.dict(os.environ, {"PLAN_UPDATE_MODE": "live", "COMMIT_ENABLED": "true"}):
            settings = pu.Settings.from_env()
        self.assertEqual((settings.mode, settings.commit_enabled), ("live", True))
        self.assertFalse(hasattr(settings, "allowed_child_ids"))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(pu.Settings.from_env().mode, "off")      # default off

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


LATER, LATER2 = "plan-0003", "plan-0004"
S_LATE_FULL, S_LATE_MORN = "late-full", "late-morn"


def later_request(*plan_ids, **over):
    later = [pu.LaterDays(pid, [pu.SessionChoice(S_LATE_FULL, "MONDAY"), pu.SessionChoice(S_LATE_MORN, "THURSDAY")])
             for pid in plan_ids]
    return {"later": later, **over}


def later_result(*nodes):
    return ChildPlansResult(child_id=CHILD, plans=[parse_plan(n) for n in nodes],
                            sessions=[SessionRef(id=s) for s in (S_FULL, S_MORN, S_LATE_FULL, S_LATE_MORN)])


class LaterFamly(FakeFamly):
    def reader(self, child_id):
        return later_result(*self.nodes)


def three_plans(**kw):
    """Plan in force to 2027-04-01, then two later plans (another session set, e.g. turning 3)."""
    return LaterFamly([plan_node(end="2027-04-01"),
                       plan_node(LATER, start="2027-04-01", end="2027-09-01"),
                       plan_node(LATER2, start="2027-09-01", end=None)], **kw)


def booked(node):
    return [(b["sessionId"], b["day"], b["fundable"]) for b in node["planParts"][0]["sessionBookings"]]


class FundedProductTests(StoreCase):
    """Famly's automatic products (isVirtual) are never sent back, and a funded plan is sent with none at all."""
    AUTO = {"productId": "meals", "day": "MONDAY", "amount": 1, "isVirtual": True}
    MEAL = {"productId": "meals", "day": "TUESDAY", "amount": 1, "isVirtual": False}

    def plans(self, **over):
        nodes = three_plans().nodes
        for node in nodes:
            node["planParts"][0]["productBookings"] = [dict(self.AUTO), dict(self.MEAL)]
            node.update(over)
        return nodes

    def products(self, plan):
        return plan["planParts"][0]["productBookings"]

    def test_change_of_hours_sends_no_products_on_funded_plans(self):
        nodes = self.plans()
        body, _ = pu.build_update_body(parse_plan(nodes[0]), request(), None, {S_FULL, S_MORN})
        self.assertEqual(self.products(body["plan"]), [])
        for sessions in (None, [(S_FULL, "MONDAY")]):
            self.assertEqual(self.products(pu.editor.build_edit_body(parse_plan(nodes[1]), sessions=sessions)["plan"]), [])

    def test_without_funding_only_the_booked_ones_are_kept(self):
        nodes = self.plans(publicFundingSettings=None)
        body, _ = pu.build_update_body(parse_plan(nodes[0]), request(), None, {S_FULL, S_MORN})
        self.assertEqual(self.products(body["plan"]), [self.MEAL])
        self.assertEqual(self.products(pu.editor.build_edit_body(parse_plan(nodes[1]))["plan"]), [self.MEAL])

    def test_a_stored_body_with_products_is_refused(self):
        famly = three_plans()
        for where, automatic in (("plan", True), ("plan", False), ("later", True), ("later", False)):
            proposal = self.approved(famly, **later_request(LATER, LATER2))
            row = store.get(proposal.update_id)
            plan = row.body["plan"] if where == "plan" else row.body["laterEdits"][0]["body"]["plan"]
            plan["planParts"][0]["productBookings"] = [dict(self.AUTO if automatic else self.MEAL)]
            with store._connect() as c:
                c.execute("UPDATE plan_updates SET body = ? WHERE update_id = ?", (json.dumps(row.body), row.update_id))
            famly.calls.clear()
            with self.assertRaises(pu.PlanUpdateRefused):
                self.commit(famly, proposal.update_id)
            self.assertEqual(famly.calls, [])

    def test_the_approver_is_told_when_a_doubled_plan_is_put_right(self):
        for products, told in (([self.AUTO], False), ([self.AUTO, self.MEAL], True)):
            node = plan_node()
            node["planParts"][0]["productBookings"] = [dict(p) for p in products]
            warnings = self.propose(FakeFamly([node])).warnings
            self.assertEqual(any("charged twice" in w for w in warnings), told)

    def test_products_booked_on_the_saved_funded_plan_are_flagged(self):
        famly = FakeFamly([plan_node()])
        proposal = self.approved(famly)
        post = famly.post

        def adds_one(path, params=None, json_body=None):
            out = post(path, params, json_body)
            if params["preview"] == "false":
                famly.nodes[-1]["planParts"][0]["productBookings"] = [dict(self.MEAL)]
            return out
        famly.post = adds_one
        outcome = self.commit(famly, proposal.update_id)
        self.assertEqual((outcome.status, outcome.detail), (store.NEEDS_ATTENTION, "funded_products_booked"))
        from actions.plan_change import messages
        self.assertIn(outcome.detail, messages.COMMIT_TEXT)

    def test_adding_funding_takes_the_products_off(self):
        node = self.plans(publicFundingSettings=None)[0]
        body, _ = pu.build_update_body(parse_plan(node), request(
            sessions=None, funding=pu.FundingChange(method="ASSISTED", hours=15)), None, {S_FULL})
        self.assertEqual(self.products(body["plan"]), [])


class LaterPlanTests(StoreCase):
    def test_propose_previews_every_later_plan_with_its_own_days_and_writes_nothing(self):
        famly = three_plans()
        proposal = self.propose(famly, **later_request(LATER, LATER2))
        self.assertEqual(proposal.new_to, "2027-04-01")            # the new plan still meets the next plan
        edits = proposal.body["laterEdits"]
        self.assertEqual([e["planId"] for e in edits], [LATER, LATER2])
        late = edits[0]["body"]["plan"]
        self.assertEqual((late["id"], late["from"], late["to"]), (LATER, "2027-04-01", "2027-09-01"))
        self.assertEqual(booked(late), [(S_LATE_FULL, "MONDAY", None), (S_LATE_MORN, "THURSDAY", None)])
        self.assertEqual(late["planParts"][0]["totalAdjustments"], [])   # old rounding never carried
        self.assertEqual(late["planParts"][0]["discounts"], [{"id": "disc-1"}])
        self.assertEqual([(e["oldEstimate"], e["newEstimate"]) for e in proposal.later], [(800.0, 700.0)] * 2)
        self.assertEqual([c[:2] for c in famly.calls], [("post", True), ("put", True), ("put", True)])
        self.assertTrue(any("later plans" in n for n in proposal.notes))

    def test_later_plans_must_match_the_childs_later_plans_exactly(self):
        for later in ((LATER,), (LATER, LATER2, "plan-other"), (LATER, LATER)):
            with self.subTest(later=later):
                with self.assertRaises(pu.PlanUpdateError) as caught:
                    self.propose(three_plans(), **later_request(*later))
                self.assertEqual(caught.exception.code, "later_plans_differ")
        with self.assertRaises(pu.PlanUpdateError) as caught:
            self.propose(three_plans(), sessions=None, funding=pu.FundingChange(hours=30), **later_request(LATER))
        self.assertEqual(caught.exception.code, "later_without_days")

    def test_unknown_session_on_a_later_plan_is_a_hard_error(self):
        bad = [pu.LaterDays(LATER, [pu.SessionChoice("nope", "MONDAY")]), pu.LaterDays(LATER2, [])]
        with self.assertRaises(pu.PlanUpdateError) as caught:
            self.propose(three_plans(), later=bad)
        self.assertEqual(caught.exception.code, "unknown_session")

    def test_a_preview_that_moves_a_later_plan_stops_the_proposal(self):
        famly = three_plans(move_put=True)
        with self.assertRaises(pu.PlanUpdateError) as caught:
            self.propose(famly, **later_request(LATER, LATER2))
        self.assertEqual(caught.exception.code, "later_plan_preview")
        self.assertFalse([p for p in famly.puts if not p[1]])     # nothing saved

    def test_commit_creates_then_saves_each_later_plan_in_order_and_reads_back(self):
        famly = three_plans()
        proposal = self.approved(famly, **later_request(LATER, LATER2))
        famly.calls.clear()
        outcome = self.commit(famly, proposal.update_id)
        self.assertEqual(outcome.status, store.COMMITTED, outcome.detail)
        self.assertEqual(famly.calls, [("post", True, None), ("post", False, None),
                                       ("put", True, LATER), ("put", False, LATER),
                                       ("put", True, LATER2), ("put", False, LATER2)])
        nodes = {n["id"]: n for n in famly.nodes}
        self.assertNotIn(LATER, nodes)                            # the saved plan has a new id
        self.assertEqual(booked(nodes[LATER + "-saved"])[0][:2], (S_LATE_FULL, "MONDAY"))
        self.assertEqual(nodes[OLD]["to"], "2027-01-04")
        with self.assertRaises(pu.PlanUpdateRefused):           # committed: never sent twice
            self.commit(famly, proposal.update_id)

    def test_first_later_failure_stops_the_rest_and_needs_attention(self):
        famly = three_plans(fail_put={LATER})
        proposal = self.approved(famly, **later_request(LATER, LATER2))
        outcome = self.commit(famly, proposal.update_id)
        self.assertEqual((outcome.status, outcome.detail), (store.NEEDS_ATTENTION, "later_plan_failed"))
        self.assertFalse([p for p in famly.puts if p[0] == LATER2 and not p[1]])   # LATER2 never saved
        self.assertEqual(store.get(proposal.update_id).status, store.NEEDS_ATTENTION)

    def test_later_plan_that_does_not_read_back_needs_attention(self):
        famly = three_plans(ignore_put=True)
        proposal = self.approved(famly, **later_request(LATER, LATER2))
        outcome = self.commit(famly, proposal.update_id)
        self.assertEqual((outcome.status, outcome.detail), (store.NEEDS_ATTENTION, "later_plan_not_set"))
        self.assertEqual(len([p for p in famly.puts if not p[1]]), 1)

    def test_plans_changed_since_the_preview_refuses_and_sends_nothing(self):
        famly = three_plans()
        proposal = self.approved(famly, **later_request(LATER, LATER2))
        famly.nodes[2]["version"] += 1
        famly.calls.clear()
        with self.assertRaises(pu.PlanUpdateRefused):
            self.commit(famly, proposal.update_id)
        self.assertEqual(famly.calls, [])

    def test_change_on_a_future_plans_start_edits_it_in_place_without_a_new_plan(self):
        famly = three_plans()
        request_days = [pu.SessionChoice(S_LATE_FULL, "TUESDAY")]
        proposal = self.approved(famly, effective_date=date(2027, 4, 1), sessions=request_days,
                                 later=[pu.LaterDays(LATER2, request_days)])
        self.assertIsNone(proposal.body["plan"])
        self.assertIsNone(proposal.new_to)
        self.assertEqual([e["planId"] for e in proposal.body["laterEdits"]], [LATER, LATER2])
        self.assertEqual((proposal.old_plan_id, proposal.new_estimate), (LATER, 700.0))
        famly.calls.clear()
        outcome = self.commit(famly, proposal.update_id)
        self.assertEqual(outcome.status, store.COMMITTED, outcome.detail)
        self.assertFalse([c for c in famly.calls if c[0] == "post"])     # nothing created
        self.assertEqual({n["id"]: n["to"] for n in famly.nodes}[OLD], "2027-04-01")   # untouched

    def test_change_on_the_start_of_the_plan_in_force_today_is_refused(self):
        famly = LaterFamly([plan_node(start="2026-12-01")])
        with self.assertRaises(pu.PlanUpdateError) as caught:
            pu.propose(request(effective_date=TODAY), settings=LIVE, reader=famly.reader, client=famly, today=TODAY)
        self.assertEqual(caught.exception.code, "later_plan_refused")
        self.assertEqual(famly.calls, [])

    def test_in_place_row_committed_once_the_plan_has_started_is_refused(self):
        famly = three_plans()
        days = [pu.SessionChoice(S_LATE_FULL, "TUESDAY")]
        proposal = self.approved(famly, effective_date=date(2027, 4, 1), sessions=days,
                                 later=[pu.LaterDays(LATER2, days)])
        famly.calls.clear()
        with self.assertRaises(pu.PlanUpdateRefused):
            self.commit(famly, proposal.update_id, today=date(2027, 4, 1))
        self.assertEqual(famly.calls, [])

    def test_create_read_back_problem_stops_the_later_saves(self):
        famly = three_plans(trims=False)
        proposal = self.approved(famly, **later_request(LATER, LATER2))
        outcome = self.commit(famly, proposal.update_id)
        self.assertEqual(outcome.status, store.NEEDS_ATTENTION)
        self.assertFalse([p for p in famly.puts if not p[1]])

    def test_later_body_for_another_child_is_refused(self):
        famly = three_plans()
        proposal = self.approved(famly, **later_request(LATER, LATER2))
        row = store.get(proposal.update_id)
        row.body["laterEdits"][1]["body"]["plan"]["childId"] = "child-other"
        with store._connect() as c:
            c.execute("UPDATE plan_updates SET body = ? WHERE update_id = ?",
                      (__import__("json").dumps(row.body), row.update_id))
        famly.calls.clear()
        with self.assertRaises(pu.PlanUpdateRefused):
            self.commit(famly, proposal.update_id)
        self.assertEqual(famly.calls, [])
