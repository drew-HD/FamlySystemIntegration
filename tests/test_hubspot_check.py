"""hubspot-nightly-check: the read-only funding, date and fee checks, the Slack list (grouped, deal link, new ones
marked), closed stages left out, a failed search stops, dry run posts nothing. Fakes only; made-up figures."""

import tempfile
import unittest
from datetime import date
from pathlib import Path

from actions.hubspot_check import runner

PLAN_AT = "2026-10-29T10:00:00Z"


class FakeHubSpot:
    def __init__(self, deals, history=None, fail_search=False):
        self.deals, self.history, self.fail_search = deals, history or {}, fail_search
        self.gets = []

    def stage_names(self):
        return {"live": ("Operations", "Active In School"), "left": ("Operations", "Left Nursery"),
                "sales": ("Sales", "New")}

    def search_deals(self, filters, properties):
        if self.fail_search:
            raise RuntimeError("boom")
        stages = set(filters[0]["values"])
        return [d for d in self.deals if d["dealstage"] in stages]

    def _get(self, path, params=None):
        deal_id = path.rsplit("/", 1)[-1]
        self.gets.append(deal_id)
        if deal_id == "bad":
            raise RuntimeError("read failed")
        return {"propertiesWithHistory": self.history.get(deal_id, {})}


class FakeWriter:
    def __init__(self, fail=()):
        self.fail, self.writes = set(fail), []

    def write_funding_start(self, deal_id, value):
        if deal_id in self.fail:
            raise RuntimeError("refused")
        self.writes.append((deal_id, value))


def deal(deal_id, stage="live", **props):
    base = {"id": deal_id, "dealstage": stage, "child_first_name": "Testchild", "child_last_name": deal_id,
            "actual_start_date_1": "2025-01-06", "end_date": "2027-08-31"}
    base.update(props)
    return base


def funded(deal_id, **props):
    values = {"funding_start_date": "2025-09-01", "funding_end_date": "2027-08-31", "funding_amount": "1000",
              "funded_hours_per_month": "95", "n15_or_30_hour_funding": "30 Hours"}
    values.update(props)
    return deal(deal_id, **values)


def h(*pairs):
    return [{"value": v, "timestamp": t} for t, v in pairs]


class HubSpotCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.posts = []

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, text):
        self.posts.append(text)
        return True

    def run_check(self, hubspot, dry_run=False):
        self.posts = []
        return runner.run(hubspot, dry_run=dry_run, post=self.post, today=date(2026, 12, 1),
                          state_file=self.dir / "state.json", reports_dir=self.dir / "reports")

    def codes(self, hubspot):
        issues, _, _ = runner.check(hubspot, hubspot.search_deals([{"values": ["live"]}], []))
        return {key for key in issues}

    def test_clean_funded_deal_has_no_issue_and_says_all_clear(self):
        result = self.run_check(FakeHubSpot([funded("1")]))
        self.assertEqual(result["openIssues"], 0)
        self.assertIn("no open issues", self.posts[0])

    def test_date_misalignment(self):
        hub = FakeHubSpot([funded("1", funding_start_date="2024-12-01"),
                           funded("2", funding_end_date="2025-08-31"),
                           funded("3", end_date="2025-06-30", funding_start_date="2025-09-01")])
        found = self.codes(hub)
        self.assertFalse([k for k in found if k[1] == "1"])          # early funding start is fine, not listed
        self.assertIn((runner.END_BEFORE_START, "2"), found)
        self.assertIn((runner.START_AFTER_LEAVE, "3"), found)

    def test_checks_use_the_effective_funding_start(self):
        # funding from 2024-09-01, child starts 2025-01-06, funding ends 2024-12-31: ends before the child's
        # funding can begin; leave 2024-12-20 with early funding: effective start is after the leave date
        hub = FakeHubSpot([funded("ends", funding_start_date="2024-09-01", funding_end_date="2024-12-31"),
                           funded("leaves", funding_start_date="2024-09-01", end_date="2024-12-20"),
                           funded("fine", funding_start_date="2024-09-01", funding_end_date="2025-01-06")])
        self.assertEqual(self.codes(hub), {(runner.END_BEFORE_START, "ends"), (runner.START_AFTER_LEAVE, "leaves")})
        self.assertEqual(runner.effective_funding_start(date(2024, 9, 1), date(2025, 1, 6)), date(2025, 1, 6))
        self.assertEqual(runner.effective_funding_start(date(2025, 9, 1), date(2025, 1, 6)), date(2025, 9, 1))
        self.assertEqual(runner.effective_funding_start(date(2025, 9, 1), None), date(2025, 9, 1))

    def test_only_deals_with_an_entitlement_and_a_funding_start_are_checked(self):
        hub = FakeHubSpot([funded("no_entitlement", n15_or_30_hour_funding="", funding_end_date="2020-01-01",
                                  famly_plan_status="plan_created"),
                           funded("no_dates", funding_start_date="", funding_end_date="2020-01-01",
                                  famly_plan_status="plan_created"),
                           funded("no_hours", funded_hours_per_month="0", funding_amount="27000"),
                           funded("bad_end", funding_end_date="2025-08-31")])
        hub.history = {d: {"famly_plan_status": h((PLAN_AT, "plan_created")),
                           "funding_end_date": h(("2026-11-20T09:00:00Z", "2020-01-01"),
                                                 ("2025-01-01T09:00:00Z", "2027-08-31"))}
                       for d in ("no_entitlement", "no_dates")}
        self.assertEqual(self.codes(hub), {(runner.END_BEFORE_START, "bad_end"),
                                           (runner.DATES_CHANGED, "no_entitlement"),
                                           (runner.DATES_CHANGED, "no_dates")})   # changed since the plan: listed
        hub.history["no_entitlement"] = {"famly_plan_status": h((PLAN_AT, "plan_created")),
                                         "n15_or_30_hour_funding": h(("2026-11-20T09:00:00Z", ""),
                                                                     ("2025-01-01T09:00:00Z", "30 Hours"))}
        hub.history.pop("no_dates")
        self.assertEqual(self.codes(hub), {(runner.END_BEFORE_START, "bad_end"),
                                           (runner.DATES_CHANGED, "no_entitlement")})   # entitlement removed

    def test_early_funding_start_is_never_written_or_listed(self):
        hub = FakeHubSpot([funded("early", funding_start_date="2024-12-01"), funded("ok")])
        result = self.run_check(hub)
        self.assertEqual(result["openIssues"], 0)
        self.assertNotIn("fundingStartFixed", result)
        self.assertIn("no open issues", self.posts[0])
        self.assertFalse(hasattr(runner, "apply_fixes"))

    def test_funding_start_change_counts_only_when_the_effective_start_moves(self):
        status = h((PLAN_AT, "plan_created"))
        fs = lambda now, then: {"famly_plan_status": status,                                    # noqa: E731
                                "funding_start_date": h(("2026-12-02T03:00:00Z", now),
                                                        ("2025-01-01T09:00:00Z", then))}
        history = {"to_start": fs("2025-01-06", "2024-12-01"),     # early -> start date: same effective start
                   "reverted": fs("2024-12-01", "2025-01-06"),     # start date -> early again (the revert)
                   "early_move": fs("2024-11-01", "2024-12-01"),   # stays before the child's start
                   "later": fs("2025-04-01", "2025-01-06"),        # funding now begins after the child: real
                   "earlier": fs("2025-01-06", "2025-04-01")}      # funding now begins with the child: real
        hub = FakeHubSpot([funded(d, famly_plan_status="plan_created",
                                  funding_start_date=history[d]["funding_start_date"][0]["value"])
                           for d in history], history)
        self.assertEqual(self.codes(hub), {(runner.DATES_CHANGED, "later"), (runner.DATES_CHANGED, "earlier")})

    def test_effective_start_uses_the_child_start_at_plan_time(self):
        # plan made with start 2025-03-03 and funding 2025-01-06 (effective 03-03); start moved to 2025-01-06:
        # the effective funding start is now 01-06 -> funding changed AND start changed
        status = h((PLAN_AT, "plan_created"))
        history = {"x": {"famly_plan_status": status,
                         "actual_start_date_1": h(("2026-11-20T09:00:00Z", "2025-01-06"),
                                                  ("2025-01-01T09:00:00Z", "2025-03-03")),
                         "funding_start_date": h(("2026-11-20T09:00:00Z", "2025-01-06"),
                                                 ("2025-01-01T09:00:00Z", "2025-01-07"))}}
        hub = FakeHubSpot([funded("x", famly_plan_status="plan_created", funding_start_date="2025-01-06")],
                          history)
        self.assertEqual(self.codes(hub), {(runner.DATES_CHANGED, "x"), (runner.START_CHANGED, "x")})

    def test_start_with_no_history_before_the_plan_uses_todays_start(self):
        status = h((PLAN_AT, "plan_created"))
        history = {"y": {"famly_plan_status": status,
                         "actual_start_date_1": h(("2026-11-20T09:00:00Z", "2025-01-06")),   # set after the plan
                         "funding_start_date": h(("2026-11-20T09:00:00Z", "2024-11-01"),
                                                 ("2025-01-01T09:00:00Z", "2024-12-01"))}}
        hub = FakeHubSpot([funded("y", famly_plan_status="plan_created", funding_start_date="2024-11-01")],
                          history)
        self.assertNotIn((runner.DATES_CHANGED, "y"), self.codes(hub))

    def test_the_writer_sends_only_funding_start_date_once(self):
        from core.hubspot import HubSpotDealWriter
        writer = HubSpotDealWriter.__new__(HubSpotDealWriter)
        calls = []
        writer._call = lambda *a, **k: calls.append((a, k))
        writer.write_funding_start("42", "2025-01-06")
        self.assertEqual(calls, [(("PATCH", "/crm/v3/objects/deals/42"),
                                  {"json_body": {"properties": {"funding_start_date": "2025-01-06"}},
                                   "attempts": 1})])
        for bad in ("06/01/2025", "2025-13-01", "", None):
            with self.assertRaises(ValueError):
                writer.write_funding_start("42", bad)
        self.assertEqual(len(calls), 1)

    def test_funding_dates_changed_after_plan_only_when_the_value_differs(self):
        status = h((PLAN_AT, "plan_created"), ("2026-10-28T10:00:00Z", "needs_attention"))
        history = {
            "moved": {"famly_plan_status": status,
                      "funding_start_date": h(("2026-11-20T09:00:00Z", "2026-01-05"), ("2026-01-01T09:00:00Z",
                                                                                      "2025-09-01"))},
            "resaved": {"famly_plan_status": status,
                        "funding_start_date": h(("2026-11-20T09:00:00Z", "2025-09-01"), ("2026-01-01T09:00:00Z",
                                                                                        "2025-09-01"))},
            "before": {"famly_plan_status": status,
                       "funding_end_date": h(("2026-09-01T09:00:00Z", "2027-08-31"))},
        }
        hub = FakeHubSpot([funded(i, famly_plan_status="plan_created") for i in history] +
                          [funded("noplan", famly_plan_status="")], history)
        hub.history["noplan"] = {"funding_start_date": h(("2026-11-20T09:00:00Z", "2026-01-05"))}
        found = {k for k in self.codes(hub) if k[0] == runner.DATES_CHANGED}
        self.assertEqual(found, {(runner.DATES_CHANGED, "moved")})

    def test_funding_end_set_by_an_applied_reconfirmation_is_not_listed(self):
        base = {"famly_plan_status": h((PLAN_AT, "plan_created")),
                "famly_funding_reconfirmation_status": h(("2026-12-20T09:00:00Z", "applied"),
                                                         ("2026-12-19T09:00:00Z", "pending"))}
        before = ("2026-09-01T09:00:00Z", "2026-12-31")
        copied = ("2026-12-20T09:00:01Z", "2027-07-31")
        hub = FakeHubSpot([funded("ok", famly_plan_status="plan_created"), funded("later", famly_plan_status="plan_created"),
                           funded("pending", famly_plan_status="plan_created")],
                          {"ok": {**base, "funding_end_date": h(copied, before)},
                           "later": {**base, "funding_end_date": h(("2026-12-21T09:00:00Z", "2027-08-31"), copied, before)},
                           "pending": {**base, "famly_funding_reconfirmation_status": h(("2026-12-19T09:00:00Z", "pending")),
                                       "funding_end_date": h(copied, before)}})
        issues, _, _ = runner.check(hub, hub.deals)
        self.assertEqual(sorted(issues), [(runner.DATES_CHANGED, "later"), (runner.DATES_CHANGED, "pending")])

    def test_applied_without_copied_dates_hides_nothing(self):
        hub = FakeHubSpot([funded("1", famly_plan_status="plan_created")], {"1": {
            "famly_plan_status": h((PLAN_AT, "plan_created")),
            "famly_funding_reconfirmation_status": h(("2026-12-20T09:00:00Z", "applied")),
            "funding_end_date": h(("2026-11-20T09:00:00Z", "2027-05-31"), ("2026-09-01T09:00:00Z", "2026-12-31"))}})
        self.assertEqual(list(runner.check(hub, hub.deals)[0]), [(runner.DATES_CHANGED, "1")])

    def test_start_date_changed_after_plan_and_history_failure_is_counted_not_fatal(self):
        status = h((PLAN_AT, "plan_created"))
        history = {"moved": {"famly_plan_status": status,
                             "actual_start_date_1": h(("2026-11-20T09:00:00Z", "2025-02-03"),
                                                      ("2025-01-01T09:00:00Z", "2025-01-06"))}}
        hub = FakeHubSpot([deal("moved", famly_plan_status="plan_created", actual_start_date_1="2025-02-03"),
                           funded("bad", famly_plan_status="plan_created"), deal("noplan")], history)
        result = self.run_check(hub, dry_run=True)
        self.assertEqual(result["codes"], {runner.START_CHANGED: 1})
        self.assertEqual(result["historyReadFailed"], 1)
        self.assertNotIn("noplan", hub.gets)              # no history read before a plan exists

    def test_slack_list_grouped_with_deal_link_and_new_marked(self):
        hub = FakeHubSpot([funded("1", funding_end_date="2025-08-31")])
        self.run_check(hub)
        self.assertNotIn(runner.NEW_MARK, self.posts[0])      # first night: no state, nothing marked new
        hub.deals.append(funded("2", end_date="2025-06-30"))
        self.run_check(hub)
        text = self.posts[0]
        self.assertIn(runner.ISSUES[runner.END_BEFORE_START][0], text)
        self.assertIn("_How to fix:_", text)
        self.assertIn("Testchild 2: deal", text)
        line_1 = next(line for line in text.splitlines() if line.startswith("• Testchild 1"))
        line_2 = next(line for line in text.splitlines() if line.startswith("• Testchild 2"))
        self.assertNotIn(runner.NEW_MARK, line_1)
        self.assertTrue(line_2.endswith(runner.NEW_MARK))

    def test_closed_stages_and_other_pipelines_are_left_out(self):
        hub = FakeHubSpot([funded("1", stage="left", funding_end_date="2025-08-31"),
                           funded("2", stage="sales", funding_end_date="2025-08-31")])
        result = self.run_check(hub)
        self.assertEqual((result["deals"], result["openIssues"]), (0, 0))

    def test_dry_run_posts_nothing_and_a_failed_search_stops(self):
        result = self.run_check(FakeHubSpot([funded("1", funding_end_date="2025-08-31")]), dry_run=True)
        self.assertEqual(self.posts, [])
        self.assertFalse((self.dir / "state.json").exists())
        self.assertIn("Testchild 1", result["messages"][0])
        csv_text = Path(result["report"]).read_text(encoding="utf-8")
        self.assertNotIn("Testchild", csv_text)                # no names in reports CSV
        with self.assertRaises(runner.CheckAborted):
            self.run_check(FakeHubSpot([], fail_search=True))
        self.assertIn("stopped", self.posts[0])


if __name__ == "__main__":
    unittest.main()
