import logging
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from actions.adhoc_dates import cli, rules, runner
from actions.adhoc_requests import reads

TODAY = date(2026, 12, 16)
D = date.fromisoformat


def facts(**kw):
    base = dict(start=D("2026-01-05"), end=None, plans=[], approved=[TODAY], tagged=True)
    return rules.Facts(**{**base, **kw})


class RulesTests(unittest.TestCase):
    def check(self, want, **kw):
        got = rules.decide(facts(**kw), TODAY)
        self.assertEqual((got.tag, got.set_end, got.clear_end, got.issues), want)

    def test_idle_boundary_never_had_a_plan(self):
        last = TODAY - timedelta(days=60)
        self.check((False, None, False, []), approved=[last])
        self.check((False, last - timedelta(days=1), False, []), approved=[last - timedelta(days=1)])

    def test_anything_ahead_or_pending_keeps_it_open(self):
        old = D("2026-06-01")
        self.check((False, None, False, []), approved=[old, D("2027-03-02")])
        self.check((False, None, False, []), approved=[old], pending=[D("2026-12-20")])

    def test_never_had_a_plan_leave_date_before_a_session_is_removed(self):
        self.check((False, None, True, []), end=D("2026-11-05"), approved=[D("2026-12-07")])
        self.check((False, D("2026-06-01"), False, []), end=D("2026-05-01"), approved=[D("2026-06-01")])

    def test_had_a_plan_leave_date_moves_to_the_last_ad_hoc_day(self):
        plans = [(D("2026-02-01"), D("2026-09-11"))]
        self.check((False, D("2026-12-22"), False, []), plans=plans, end=D("2026-09-10"),
                   approved=[D("2026-12-21"), D("2026-12-22")])
        self.check((False, D("2026-12-22"), False, []), plans=plans, approved=[D("2026-12-22")])
        self.check((False, None, False, []), plans=plans, end=D("2026-12-22"), approved=[D("2026-12-22")])

    def test_a_later_leave_date_is_never_brought_forward(self):
        for plans in ([], [(D("2026-02-01"), D("2026-03-01"))]):
            self.check((False, None, False, []), plans=plans, end=D("2027-08-31"), approved=[D("2026-06-01")])

    def test_a_current_or_future_plan_is_never_touched(self):
        for plan in ((D("2026-01-01"), None), (D("2026-01-01"), D("2026-12-17")), (D("2027-02-01"), D("2028-01-01"))):
            self.check((False, None, False, []), plans=[plan], tagged=False)
            self.check((False, None, False, [rules.PLAN_AND_LATER_SESSION]), plans=[plan], tagged=False,
                       end=D("2026-12-01"))
        self.check((True, TODAY, False, []), plans=[(D("2026-01-01"), D("2026-12-16"))], tagged=False)

    def test_a_current_or_future_plan_loses_the_tag(self):
        for plan in ((D("2026-01-01"), None), (D("2027-02-01"), D("2028-01-01"))):
            for approved in ([], [TODAY]):
                got = rules.decide(facts(plans=[plan], approved=approved), TODAY)
                self.assertEqual((got.untag, got.tag, got.set_end, got.clear_end), (True, False, None, False))
        self.assertFalse(rules.decide(facts(plans=[(D("2026-01-01"), D("2026-12-16"))]), TODAY).untag)   # ended
        self.assertFalse(rules.decide(facts(approved=[]), TODAY).changes)      # tagged, no plan, no sessions: kept

    def test_a_nursery_without_the_tag_still_gets_its_dates(self):
        self.check((False, None, True, [rules.NO_TAG]), tagged=None, end=D("2026-12-01"))

    def test_sessions_only_during_an_old_plan_do_nothing(self):
        self.check((False, None, False, []), plans=[(D("2026-02-01"), D("2026-09-11"))], approved=[D("2026-09-10")],
                   tagged=False)
        self.check((False, None, False, []), approved=[], tagged=False)

    def test_tag_and_issues(self):
        self.check((True, None, False, []), tagged=False)
        self.check((False, None, False, [rules.AWAITING_PLAN]), tagged=False, operations_deal=True)
        self.check((True, None, False, [rules.NO_START]), tagged=False, start=None)
        self.check((False, None, False, [rules.BEFORE_START]), start=D("2027-01-01"), end=D("2026-12-01"))


def purchase(child, *days, approved="x", rejected=None):
    return {"id": f"{child}{days}", "approvedAt": approved, "rejectedAt": rejected, "child": {"id": child},
            "sessionBookings": [{"purchaseDate": d} for d in days]}


class Gql:
    def __init__(self, purchases, dates, names, write_error=None, ignore_writes=False, test_ids=()):
        self.rows, self.dates, self.names = purchases, dates, names
        self.carrying = []
        self.pages, self.late = None, []
        self.sent, self.write_error, self.ignore, self.test_ids = [], write_error, ignore_writes, test_ids

    def execute(self, query_path, variables, operation_name):
        if operation_name == "AdhocDatesPurchases":
            if "childIds" in variables:
                rows, cursor = [p for p in self.rows if p["child"]["id"] in variables["childIds"]] + self.late, None
            else:
                pages = self.pages or [self.rows]
                at = variables["after"] or 0
                rows, cursor = pages[at], at + 1 if at + 1 < len(pages) else None
            return {"data": {"finance": {"purchases": {"filter": {"purchases": rows, "cursor": cursor}}}}}
        if operation_name == "AdhocDatesChildrenList":
            return {"data": {"childrenList": {"next": None, "children": [
                {"id": c, "name": {"fullName": n}, "isTestChild": c in self.test_ids} for c, n in self.names.items()
                if "tagIds" not in variables["filter"] or c in self.carrying]}}}
        if operation_name == "AdhocDatesActiveDates":
            return {"data": {"attendance": {"childActiveDates": {
                "readChildActiveDates": self.dates[variables["childId"]]}}}}
        assert operation_name == "EditChildActiveDates", operation_name
        self.sent.append(variables)
        if not self.ignore:
            new = variables["childActiveDates"]
            info = new.get("endInfo")
            self.dates[variables["childId"]] = {"startDate": new["startDate"], "endInfo": info and {
                "endDate": info["endDate"], "additionalInfo": info["additionalInfo"],
                "reasonForLeaving": {"id": info["reasonForLeavingId"]}}}
        if self.write_error:
            raise self.write_error
        return {"data": {}}


class Rest:
    def __init__(self, tagged=(), plans=None):
        self.tagged, self.plan_rows, self.posts = set(tagged), plans or {}, []

    def get(self, path, params=None):
        if path == "/v2/tags":
            return [{"tagId": "t1", "title": "Ad Hoc Only", "institutionId": params["institutionId"], "deletedAt": None}]
        if path.strip("/").startswith("v2/plans"):
            return self.plan_rows if self.plan_rows == {"odd": 1} else {"plans": self.plan_rows.get(params["childId"], [])}
        return {"child": {}, "tags": [{"tagId": "t1"}] if path.split("/")[3] in self.tagged else []}

    def post(self, path, params=None, json_body=None):
        self.posts.append((path, json_body))
        (self.tagged.discard if path.endswith("/unassign") else self.tagged.add)(json_body["childId"])


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.NOTSET)               # other test modules switch logging off
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, value in ((("STATE_PATH"), Path(tmp.name) / "state.json"),):
            patcher = mock.patch.object(runner, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(reads, "sites", lambda: [("Westminster", "inst")])
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(os.environ, {"ADHOC_LEAVE_DATES": "live"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.posts = []

    def go(self, gql, rest, confirm=True, deals=lambda c: False, **kw):
        return runner.run(runner.Famly(gql, rest, deals), confirm=confirm, today=TODAY,
                          post=lambda t: self.posts.append(t) or True, **kw)

    def two(self, **kw):
        """a: never a plan, leave date before a session. b: had a plan, left 10 Sep, ad hoc on 22 Dec."""
        gql = Gql([purchase("a", "2026-12-07"), purchase("b", "2026-12-22")],
                  {"a": {"startDate": "2026-11-05", "endInfo": {"endDate": "2026-11-05"}},
                   "b": {"startDate": "2026-07-20", "endInfo": {"endDate": "2026-09-10", "additionalInfo": "Price",
                                                                 "reasonForLeaving": {"id": "r9"}}}},
                  {"a": "Ann A", "b": "Bo <B>"}, **kw)
        return gql, Rest(tagged=["a"], plans={"b": [{"id": "p", "from": "2026-08-03", "to": "2026-09-11"}]})

    def test_list_only_writes_and_posts_nothing(self):
        gql, rest = self.two()
        out = self.go(gql, rest, confirm=False)
        self.assertEqual((out["toChange"], gql.sent, rest.posts, self.posts), (2, [], [], []))
        self.assertEqual(out["secondReadDiffers"], 0)
        self.assertFalse(runner.STATE_PATH.exists())

    def test_live_writes_keep_the_start_and_the_recorded_reason(self):
        gql, rest = self.two()
        out = self.go(gql, rest)
        self.assertEqual([s["childActiveDates"] for s in gql.sent], [
            {"startDate": "2026-11-05"},
            {"startDate": "2026-07-20", "endInfo": {"endDate": "2026-12-22", "reasonForLeavingId": "r9",
                                                    "additionalInfo": "Price"}}])
        self.assertEqual(rest.posts, [("/v2/tags/t1/assign", {"childId": "b"})])
        self.assertEqual((out["changed"], out["failed"]), (3, 0))
        self.assertIn("Bo &lt;B&gt;", self.posts[0])
        self.assertEqual(self.go(gql, rest)["toChange"], 0)          # settled: the next night does nothing
        self.assertEqual((len(gql.sent), len(self.posts)), (2, 1))

    def test_a_write_is_sent_once_and_settled_by_the_read(self):
        gql, rest = self.two(write_error=TimeoutError())
        self.assertEqual(self.go(gql, rest)["failed"], 0)
        gql, rest = self.two(ignore_writes=True)
        out = self.go(gql, rest)
        self.assertEqual((out["failed"], len(gql.sent)), (2, 2))

    def test_dates_changed_since_the_read_are_not_overwritten(self):
        gql, rest = self.two()
        famly = runner.Famly(gql, rest, lambda c: False)
        seen = dict(gql.dates["a"])
        gql.dates["a"] = {"startDate": "2026-11-05", "endInfo": None}
        self.assertEqual((famly.write_end("a", seen, None), gql.sent), (runner.CHILD_CHANGED, []))

    def test_a_tagged_child_with_a_plan_and_no_sessions_loses_only_the_tag(self):
        gql, rest = self.two()
        gql.rows, gql.carrying = [], ["a"]
        rest.plan_rows["a"] = [{"id": "q", "from": "2027-01-01", "to": None}]
        out = self.go(gql, rest)
        self.assertEqual((rest.posts, gql.sent, out["changed"]), ([("/v2/tags/t1/unassign", {"childId": "a"})], [], 1))
        self.assertIn("tag removed", self.posts[0])

    def test_over_the_limit_writes_nothing(self):
        gql, rest = self.two()
        out = self.go(gql, rest, max_changes=1)
        self.assertEqual((out["stopped"], gql.sent, rest.posts), ("too_many_changes", [], []))

    def test_unreadable_deals_rejected_and_test_children_are_never_changed(self):
        gql, rest = self.two()

        def broken(child_id):
            raise RuntimeError("registry")
        out = self.go(gql, rest, deals=broken)
        self.assertEqual((out["toChange"], out["toCheck"], gql.sent), (0, 2, []))
        gql, rest = self.two()
        rest.plan_rows = {"odd": 1}                    # no "plans" list in the answer: never read as "no plans"
        self.assertEqual((self.go(gql, rest)["toChange"], gql.sent), (0, []))
        gql, rest = self.two(test_ids=("a", "b"))
        self.assertEqual(self.go(gql, rest)["toChange"], 0)
        gql, rest = self.two()
        gql.rows = [purchase("a", "2026-12-07", rejected="x"), purchase("b", "2026-12-22", approved=None)]
        self.assertEqual(self.go(gql, rest)["toChange"], 0)

    def test_issues_are_posted_once_and_names_never_logged(self):
        gql, rest = self.two()
        with self.assertLogs("actions.adhoc_dates.runner", "INFO") as logs:
            self.go(gql, rest, deals=lambda c: c == "a")
        self.assertFalse(any("Ann" in line or "Bo" in line for line in logs.output))
        self.assertIn("nursery deal", self.posts[0])
        self.go(gql, rest, deals=lambda c: c == "a")
        self.assertEqual(len(self.posts), 1)

    def test_a_partial_or_odd_purchases_read_stops_before_any_write(self):
        def odd(**kw):
            return {**purchase("a", "2026-06-01"), **kw}
        for bad in ([odd(sessionBookings=[{"purchaseDate": None}])], [odd(sessionBookings=None)], None,
                    [odd(child=None)], [{"id": "x"}]):
            gql, rest = self.two()
            gql.pages = [gql.rows, bad]
            self.assertEqual(self.go(gql, rest)["stopped"], "read_failed", bad)
            self.assertEqual((gql.sent, rest.posts), ([], []))

    def test_a_short_page_with_a_cursor_is_followed(self):
        gql, rest = self.two()
        gql.pages = [[purchase("a", "2026-06-01")], [purchase("a", "2027-03-02")]]
        gql.rows = gql.pages[0] + gql.pages[1]
        gql.dates["a"]["endInfo"] = None
        self.assertEqual(self.go(gql, rest)["toChange"], 0)
        gql.pages.insert(1, [])                        # an empty page with a cursor is not the end either
        self.assertEqual(self.go(gql, rest)["toChange"], 0)

    def test_end_info_without_a_date_is_unreadable(self):
        gql, rest = self.two()
        gql.dates["a"]["endInfo"] = {"endDate": None}
        self.go(gql, rest)
        self.assertEqual([s["childId"] for s in gql.sent], ["b"])

    def test_a_booking_or_plan_made_while_it_runs_stops_both_writes(self):
        gql, rest = self.two()
        gql.late = [purchase("b", "2027-01-20")]
        gql.late[0]["id"] = "late"
        out = self.go(gql, rest)
        self.assertEqual((len(gql.sent), rest.posts, out["failed"]), (1, [], 1))      # a is unaffected
        gql, rest = self.two()
        build = runner.build

        def then_a_plan(famly, today):
            rows = build(famly, today)
            rest.plan_rows["b"].append({"id": "q", "from": "2027-01-01", "to": None})
            return rows
        with mock.patch.object(runner, "build", then_a_plan):
            self.go(gql, rest)
        self.assertEqual((len(gql.sent), rest.posts), (1, []))

    def test_unknown_and_unlisted_children_are_issues(self):
        gql, rest = self.two()
        del gql.names["b"]
        out = self.go(gql, rest, deals=lambda c: None)
        self.assertEqual((out["toChange"], out["toCheck"]), (0, 2))
        self.assertIn("registry", self.posts[0])
        self.assertIn("no nursery's child list", self.posts[0])

    def test_a_failed_post_is_reported_and_its_issues_kept_for_the_next_night(self):
        gql, rest = self.two()
        famly = runner.Famly(gql, rest, lambda c: None if c == "a" else False)
        self.assertTrue(runner.run(famly, confirm=True, today=TODAY, post=lambda t: False)["postFailed"])
        self.assertFalse(runner.STATE_PATH.exists())

    def test_confirm_needs_the_live_switch(self):
        with mock.patch.dict(os.environ, {"ADHOC_LEAVE_DATES": "dry"}), self.assertRaises(SystemExit):
            cli.handle(SimpleNamespace(confirm=True, max_changes=30))
        with mock.patch.dict(os.environ, {"ADHOC_LEAVE_DATES": ""}), self.assertRaises(RuntimeError):
            self.go(*self.two())


if __name__ == "__main__":
    unittest.main()
