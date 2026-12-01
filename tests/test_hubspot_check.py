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
        self.assertIn((runner.START_BEFORE, "1"), found)
        self.assertIn((runner.END_BEFORE_START, "2"), found)
        self.assertIn((runner.START_AFTER_LEAVE, "3"), found)

    def test_implausible_fee_inputs(self):
        hub = FakeHubSpot([funded("low_hours", funding_amount="340", funded_hours_per_month="12.5",
                                  n15_or_30_hour_funding="15 Hours"),        # £27 an hour: the known kind of case
                           funded("no_hours", funded_hours_per_month="0"),
                           funded("no_dates", funding_start_date="", funding_end_date=""),
                           funded("over", n15_or_30_hour_funding="15 Hours", funding_amount="900"),
                           funded("ok15", funding_amount="600", funded_hours_per_month="47.5",
                                  n15_or_30_hour_funding="15 Hours")])
        found = self.codes(hub)
        self.assertFalse([k for k in found if k[1] == "low_hours"])   # split funding on purpose: not flagged
        self.assertIn((runner.NO_HOURS, "no_hours"), found)
        self.assertIn((runner.DATES_MISSING, "no_dates"), found)
        self.assertIn((runner.OVER_ENTITLEMENT, "over"), found)
        self.assertFalse([k for k in found if k[1] == "ok15"])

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
        hub = FakeHubSpot([funded("1", funding_start_date="2024-12-01")])
        self.run_check(hub)
        self.assertNotIn(runner.NEW_MARK, self.posts[0])      # first night: no state, nothing marked new
        hub.deals.append(funded("2", funded_hours_per_month="0"))
        self.run_check(hub)
        text = self.posts[0]
        self.assertIn(runner.ISSUES[runner.START_BEFORE][0], text)
        self.assertIn("_How to fix:_", text)
        self.assertIn("Testchild 2: deal", text)
        line_1 = next(line for line in text.splitlines() if line.startswith("• Testchild 1"))
        line_2 = next(line for line in text.splitlines() if line.startswith("• Testchild 2"))
        self.assertNotIn(runner.NEW_MARK, line_1)
        self.assertTrue(line_2.endswith(runner.NEW_MARK))

    def test_closed_stages_and_other_pipelines_are_left_out(self):
        hub = FakeHubSpot([funded("1", stage="left", funding_start_date="2024-12-01"),
                           funded("2", stage="sales", funding_start_date="2024-12-01")])
        result = self.run_check(hub)
        self.assertEqual((result["deals"], result["openIssues"]), (0, 0))

    def test_dry_run_posts_nothing_and_a_failed_search_stops(self):
        result = self.run_check(FakeHubSpot([funded("1", funding_start_date="2024-12-01")]), dry_run=True)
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
