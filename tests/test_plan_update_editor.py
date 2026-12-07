"""plan-update editor and probe: moving a FUTURE plan's start in place (Famly's own save PUT), its guards, and
the test-children-only probe. Fake client and made-up ids throughout."""

import tempfile
import unittest
from datetime import date
from pathlib import Path

from actions.adhoc_probe.runner import ProbeRefused
from actions.plan_update import editor as ed
from actions.plan_update import probe
from actions.read_child_plans.runner import parse_plan
from tests.test_plan_estimate import list_call_plan

TODAY = date(2026, 12, 1)
LATER = "plan-later-0001"


def later_plan(**over):
    node = list_call_plan(id=LATER, **{"from": "2027-04-01"}, to=None)
    node.update(over)
    return parse_plan(node)


class FakeClient:
    """Answers the preview with the body's dates (as Famly does) unless told otherwise."""

    def __init__(self, preview_dates=None):
        self.calls, self.preview_dates = [], preview_dates

    def request(self, method, path, params=None, json_body=None):
        self.calls.append((method, path, dict(params or {}), json_body))
        plan = dict(json_body["plan"])
        if self.preview_dates:
            plan["from"], plan["to"] = self.preview_dates
        return {"plan": plan}


class NewDaysTests(unittest.TestCase):
    def test_body_replaces_the_days_keeps_fundable_and_drops_rounding(self):
        plan = later_plan()
        raw_part = plan.raw["planParts"][0]
        raw_part["totalAdjustments"] = [{"pricingGroupId": "pg", "adjustment": -0.02}]
        old_session = raw_part["sessionBookings"][0]["sessionId"]
        raw_part["sessionBookings"][0]["fundable"] = True
        body = ed.build_edit_body(plan, sessions=[(old_session, "FRIDAY"), ("sess-new", "MONDAY")])
        part = body["plan"]["planParts"][0]
        self.assertEqual([(b["sessionId"], b["day"], b["fundable"]) for b in part["sessionBookings"]],
                         [(old_session, "FRIDAY", True), ("sess-new", "MONDAY", None)])
        self.assertEqual(part["totalAdjustments"], [])
        self.assertEqual((body["plan"]["from"], body["plan"]["to"]), ("2027-04-01", None))
        self.assertEqual(ed.booked_days(body["plan"]), {(old_session, "FRIDAY"), ("sess-new", "MONDAY")})

    def test_several_parts_or_no_days_refused(self):
        plan = later_plan()
        plan.raw["planParts"].append(dict(plan.raw["planParts"][0], planPartId="part-2"))
        with self.assertRaises(ed.EditRefused):
            ed.build_edit_body(plan, sessions=[("s", "MONDAY")])
        with self.assertRaises(ed.EditRefused):
            ed.build_edit_body(later_plan(), sessions=[])

    def test_plan_on_span_needs_exactly_one_plan_with_those_dates(self):
        one = later_plan()
        twin = later_plan(id="plan-twin-0001")
        self.assertIs(ed.plan_on_span([one], "2027-04-01", None), one)
        self.assertIsNone(ed.plan_on_span([one, twin], "2027-04-01", None))
        self.assertIsNone(ed.plan_on_span([one], "2027-04-01", "2027-09-01"))

    def test_only_a_future_plan_of_the_child(self):
        with self.assertRaises(ed.EditRefused):
            ed.check_days(later_plan(), date(2027, 4, 1), [later_plan()])     # starts today
        with self.assertRaises(ed.EditRefused):
            ed.check_days(later_plan(), TODAY, [])
        ed.check_days(later_plan(), TODAY, [later_plan()])

    def test_set_days_previews_then_saves_once_and_stops_on_a_moved_preview(self):
        body = ed.build_edit_body(later_plan(), sessions=[("sess-new", "MONDAY")])
        client = FakeClient()
        ed.set_plan_days(ed.PlanEditRest(client), body, confirm=True)
        self.assertEqual([c[2] for c in client.calls], [{"preview": "true", "version": "3"}, {"version": "3"}])
        client = FakeClient()
        ed.set_plan_days(ed.PlanEditRest(client), body, confirm=False)
        self.assertEqual(len(client.calls), 1)                                # preview only
        client = FakeClient(preview_dates=("2027-05-01", None))
        with self.assertRaises(ed.EditRefused):
            ed.set_plan_days(ed.PlanEditRest(client), body, confirm=True)
        self.assertEqual(len(client.calls), 1)                                # never saved


class EditorTests(unittest.TestCase):
    def test_move_previews_then_saves_once_with_only_from_changed(self):
        client = FakeClient()
        result = ed.move_plan_start(ed.PlanEditRest(client), later_plan(), date(2027, 5, 3), today=TODAY,
                                    confirm=True, plans=[later_plan()])
        self.assertTrue(result["saved"])
        (m1, p1, q1, b1), (m2, p2, q2, b2) = client.calls
        self.assertEqual((m1, p1, q1), ("PUT", f"/v2/plans/{LATER}", {"preview": "true", "version": "3"}))
        self.assertEqual((m2, p2, q2), ("PUT", f"/v2/plans/{LATER}", {"version": "3"}))   # the real save
        self.assertEqual(b1, b2)
        self.assertEqual((b2["plan"]["from"], b2["plan"]["to"]), ("2027-05-03", None))
        raw = later_plan().raw                                             # compared with what Famly returned
        for key in ("id", "childId", "pricingGroupId", "ruleGroupId", "note", "to"):
            self.assertEqual(b2["plan"][key], raw.get(key), key)
        part, raw_part = b2["plan"]["planParts"][0], raw["planParts"][0]
        for key in ("planPartId", "billingProfileId", "discounts", "productBookings", "totalAdjustments"):
            self.assertEqual(part[key], raw_part.get(key) or [] if key in ("discounts", "productBookings",
                                                                         "totalAdjustments") else raw_part[key], key)
        self.assertEqual([(x["sessionId"], x["day"]) for x in part["sessionBookings"]],
                         [(x["sessionId"], x["day"]) for x in raw_part["sessionBookings"]])
        for key, value in b2["plan"].get("publicFundingSettings", {}).items():
            self.assertEqual(value, raw["publicFundingSettings"][key], key)

    def test_a_move_onto_or_before_the_previous_plans_start_is_refused(self):
        earlier = parse_plan(list_call_plan(id="plan-earlier-0001", **{"from": "2027-01-04"}, to="2027-04-01"))
        for new_from in (date(2027, 1, 4), date(2026, 12, 15)):         # would swallow the earlier future plan
            client = FakeClient()
            with self.subTest(new_from=new_from), self.assertRaises(ed.EditRefused):
                ed.move_plan_start(ed.PlanEditRest(client), later_plan(), new_from, today=TODAY, confirm=True,
                                   plans=[earlier, later_plan()])
            self.assertEqual(client.calls, [])
        result = ed.move_plan_start(ed.PlanEditRest(FakeClient()), later_plan(), date(2027, 2, 1), today=TODAY,
                                    confirm=True, plans=[earlier, later_plan()])
        self.assertTrue(result["saved"])                                 # earlier than before, after the earlier one

    def test_without_confirm_only_the_preview_is_sent(self):
        client = FakeClient()
        result = ed.move_plan_start(ed.PlanEditRest(client), later_plan(), date(2027, 5, 3), today=TODAY,
                                    confirm=False, plans=[later_plan()])
        self.assertFalse(result["saved"])
        self.assertEqual([c[2] for c in client.calls], [{"preview": "true", "version": "3"}])

    def test_guards_send_nothing(self):
        cases = [
            (later_plan(**{"from": "2026-11-01"}), date(2027, 1, 4)),        # plan in force: never edited
            (later_plan(**{"from": "2026-12-01"}), date(2027, 1, 4)),        # starts today: in force
            (later_plan(), date(2026, 12, 1)),                               # new start not after today
            (later_plan(), date(2027, 4, 1)),                                # same start
            (later_plan(to="2027-09-01"), date(2027, 9, 1)),                 # on/after its own (exclusive) end
            (later_plan(planParts=[]), date(2027, 5, 3)),                    # nothing to map
        ]
        for plan, new_from in cases:
            client = FakeClient()
            with self.subTest(new_from=new_from), self.assertRaises(ed.EditRefused):
                ed.move_plan_start(ed.PlanEditRest(client), plan, new_from, today=TODAY, confirm=True, plans=[plan])
            self.assertEqual(client.calls, [])

    def test_a_preview_with_other_dates_stops_before_the_save(self):
        client = FakeClient(preview_dates=("2027-05-03", "2027-06-01"))
        with self.assertRaises(ed.EditRefused):
            ed.move_plan_start(ed.PlanEditRest(client), later_plan(), date(2027, 5, 3), today=TODAY, confirm=True,
                                plans=[later_plan()])
        self.assertEqual(len(client.calls), 1)                               # preview only, no save

    def test_save_refuses_a_body_for_another_plan(self):
        rest = ed.PlanEditRest(FakeClient())
        body = ed.build_edit_body(later_plan())
        with self.assertRaises(ed.EditRefused):
            rest.save("plan-other-0001", body)
        self.assertEqual(rest.saves, 0)


class FakeProbeRest(FakeClient):
    def __init__(self, test_ids):
        super().__init__()
        self.test_ids = set(test_ids)

    def get(self, path, params=None):
        child = path.split("/")[3]
        return {"isTestChild": child in self.test_ids}


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = self.dir / "test_children.json"
        self.store.write_text('{"HDCW": "child-test-0001", "HDCITY": "child-real-0001"}', encoding="utf-8")
        self.plans = {"child-test-0001": [parse_plan(list_call_plan(id="plan-now-0001", **{"from": "2026-09-01"},
                                                                    to="2027-04-01")), later_plan()]}

    def tearDown(self):
        self.tmp.cleanup()

    def reader(self, child_id):
        return type("R", (), {"plans": self.plans[child_id]})()

    def run_probe(self, rest, site="HDCW", **kw):
        return probe.run(site, kw.pop("step", "move-start"), rest=rest, today=TODAY, out=lambda _: None,
                         reader=self.reader, store_path=self.store, reports_dir=self.dir, **kw)

    def test_only_verified_test_children_and_their_own_plans(self):
        rest = FakeProbeRest({"child-test-0001"})                     # HDCITY's child is not isTestChild
        with self.assertRaises(ProbeRefused):
            self.run_probe(rest, site="HDCITY", plan_id=LATER, new_from=date(2027, 5, 3))
        with self.assertRaises(ProbeRefused):
            self.run_probe(rest, plan_id="plan-someone-else", new_from=date(2027, 5, 3))
        self.assertFalse([c for c in rest.calls if c[0] == "PUT"])

    def test_preview_only_without_confirm_and_join_checked_after_a_save(self):
        rest = FakeProbeRest({"child-test-0001"})
        result = self.run_probe(rest, plan_id=LATER, new_from=date(2027, 5, 3))
        self.assertFalse(result["saved"])
        self.assertEqual(len(rest.calls), 1)

        before = self.reader

        def saved_reader(child_id):                                    # Famly after the save: earlier plan trimmed
            if not any(c[0] == "PUT" and "preview" not in c[2] for c in rest.calls):
                return before(child_id)
            return type("R", (), {"plans": [
                parse_plan(list_call_plan(id="plan-now-0001", **{"from": "2026-09-01"}, to="2027-05-03")),
                later_plan(**{"from": "2027-05-03"})]})()
        self.reader = saved_reader
        result = self.run_probe(rest, plan_id=LATER, new_from=date(2027, 5, 3), confirm=True)
        self.assertTrue(result["saved"] and result["previousPlanEndsOnNewStart"] and result["planStartsOnNewStart"])
        self.assertTrue(Path(result["report"]).exists())

    def test_set_days_previews_without_confirm_and_checks_the_days_after_a_save(self):
        rest = FakeProbeRest({"child-test-0001"})
        result = self.run_probe(rest, step="set-days", plan_id=LATER, days=["FRIDAY"])
        self.assertFalse(result["saved"])
        self.assertEqual([c[2] for c in rest.calls if c[0] == "PUT"], [{"preview": "true", "version": "3"}])
        session = later_plan().raw["planParts"][0]["sessionBookings"][0]["sessionId"]

        def saved_reader(child_id):
            plan = later_plan()
            plan.raw["planParts"][0]["sessionBookings"] = [{"sessionId": session, "day": "FRIDAY"}]
            return type("R", (), {"plans": [self.plans[child_id][0], plan]})()
        self.reader = saved_reader
        result = self.run_probe(rest, step="set-days", plan_id=LATER, days=["FRIDAY"], confirm=True)
        self.assertTrue(result["saved"] and result["planBooksNewDays"])
        with self.assertRaises(ed.EditRefused):                          # the plan in force is never given days
            self.run_probe(rest, step="set-days", plan_id="plan-now-0001", days=["FRIDAY"])


if __name__ == "__main__":
    unittest.main()
