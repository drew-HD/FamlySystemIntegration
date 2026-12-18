"""adhoc-fte-check: a room whose FTE drops when ad hoc is included is flagged, the closed-day booking behind it is
named, no drop is silent, a Famly read failure stops the run, state stops repeats, dry run posts nothing.
Fakes only; made-up figures."""

import tempfile
import unittest
from datetime import date
from pathlib import Path

from actions.adhoc_fte_check import runner

TODAY = date(2026, 12, 18)
MONTHS = ["2026-12-01", "2027-01-01", "2027-02-01"]
WEST = runner.SITES["HDWEST"][1]


def _totals(values: dict, capacity=18):
    return [{"period": {"from": p, "to": p}, "fteTotal": v, "capacity": capacity} for p, v in values.items()]


def site_row(rooms: dict, nursery: dict, children=None):
    """rooms: {name: {period: fte}}; nursery: {period: fte}; children: {room: [(id, name, {period: fte})]}."""
    groupings = [{"groupingId": name, "name": name, "totals": _totals(vals),
                  "children": [{"childId": cid, "name": nm,
                                "data": [{"period": {"from": p, "to": p}, "fte": f} for p, f in d.items()]}
                               for cid, nm, d in (children or {}).get(name, [])]}
                 for name, vals in rooms.items()]
    groupings.append({"groupingId": "office", "name": "Office", "totals": _totals(
        {p: None for p in nursery}, capacity=None)})
    return {"data": {"attendance": {"occupancy": {"bySiteSetV2": {
        "sites": [{"siteTitle": "x", "totals": _totals(nursery, 48), "groupings": groupings}]}}}}}


def flat_month(fte):
    return {m: fte for m in MONTHS}


class FakeFamly:
    """Answers by (site id, split, ad hoc). Missing = a flat, equal report."""

    def __init__(self, reports=None, fail_site=None):
        self.reports, self.fail_site, self.calls = reports or {}, fail_site, []

    def execute(self, query, variables, operation):
        key = (variables["siteSetId"], variables["splitBy"], variables["includeAdHocBookings"])
        self.calls.append(key + (variables["includeChildren"],))
        if variables["siteSetId"] == self.fail_site:
            raise RuntimeError("boom")
        if key in self.reports:
            return self.reports[key]
        return site_row({"Room": flat_month(5)}, flat_month(5))


def westminster_christmas():
    """Voyagers 8.6 -> 8.5 in December because of a booking on 25 Dec in Hatchlings."""
    without_days = {"2026-12-24": 26, "2026-12-25": None}
    with_days = {"2026-12-24": 26, "2026-12-25": 1}
    return {
        (WEST, "MONTH", False): site_row({"Voyagers": {**flat_month(8.6)}, "Hatchlings": flat_month(8.6)},
                                         flat_month(26.3)),
        (WEST, "MONTH", True): site_row({"Voyagers": {**flat_month(8.6), "2026-12-01": 8.5},
                                         "Hatchlings": {**flat_month(8.6), "2026-12-01": 8.7}},
                                        {**flat_month(26.3), "2026-12-01": 27}),
        (WEST, "DAY", False): site_row({"Voyagers": without_days}, without_days),
        (WEST, "DAY", True): site_row(
            {"Voyagers": {"2026-12-24": 6, "2026-12-25": 0}, "Hatchlings": with_days}, with_days,
            children={"Hatchlings": [("child-test", "AATest HDWEST", {"2026-12-25": 1}),
                                     ("child-other", "Someone Else", {"2026-12-24": 1, "2026-12-25": 0})]}),
    }


class AdhocFteCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.reports = Path(self.tmp.name) / "reports"
        self.posts = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_check(self, famly, dry_run=False, post_ok=True):
        def post(text):
            self.posts.append(text)
            return post_ok
        return runner.run(famly, dry_run=dry_run, post=post, today=TODAY, state_file=self.state,
                          reports_dir=self.reports)

    def test_drop_flagged_with_closed_day_booking_named(self):
        result = self.run_check(FakeFamly(westminster_christmas()))
        self.assertEqual(result["openIssues"], 1)              # Voyagers only; Hatchlings and nursery went up
        text = "\n".join(self.posts)
        self.assertIn("Westminster, December 2026", text)
        self.assertIn("Voyagers: 8.6 FTE without ad hoc, 8.5 with", text)
        self.assertIn("Closed day with ad hoc: 25 Dec: AATest HDWEST (Hatchlings)", text)
        self.assertNotIn("Someone Else", text)                  # FTE 0 on the closed day
        csv_text = Path(result["report"]).read_text()
        self.assertIn("child-test", csv_text)
        self.assertNotIn("AATest", csv_text)                    # no names in reports

    def test_day_reads_only_for_flagged_site_and_month(self):
        famly = FakeFamly(westminster_christmas())
        self.run_check(famly)
        days = [c for c in famly.calls if c[1] == "DAY"]
        self.assertEqual({c[0] for c in days}, {WEST})
        self.assertIn((WEST, "DAY", True, True), days)          # children only on the with-ad-hoc day read

    def test_no_drop_is_silent(self):
        result = self.run_check(FakeFamly())
        self.assertEqual(result["openIssues"], 0)
        self.assertEqual(self.posts, [])
        self.assertTrue(self.state.exists())

    def test_equal_or_rise_not_flagged_and_empty_base_ignored(self):
        flagged = runner.drops({("R", "m1"): 5, ("R", "m2"): 6, ("R", "m3"): 0, ("R", "m4"): None},
                               {("R", "m1"): 5, ("R", "m2"): 5, ("R", "m3"): None, ("R", "m4"): None})
        self.assertEqual(flagged, {})
        self.assertEqual(runner.drops({("R", "m1"): None}, {("R", "m1"): 2}), {("R", "m1"): (2, 0)})

    def test_nursery_total_drop_flagged(self):
        reports = {(WEST, "MONTH", False): site_row({"Room": flat_month(5)}, flat_month(20)),
                   (WEST, "MONTH", True): site_row({"Room": flat_month(5)}, {**flat_month(20), "2027-01-01": 19.5})}
        result = self.run_check(FakeFamly(reports))
        self.assertEqual(result["openIssues"], 1)
        self.assertIn("Whole nursery: 20 FTE without ad hoc, 19.5 with", "\n".join(self.posts))
        self.assertIn("No ad hoc booking on a closed day found", "\n".join(self.posts))

    def test_famly_failure_stops_and_saves_nothing(self):
        with self.assertRaises(runner.CheckAborted) as ctx:
            self.run_check(FakeFamly(fail_site=WEST))
        self.assertEqual(ctx.exception.code, "read_failed_HDWEST_RuntimeError")
        self.assertFalse(self.state.exists())
        self.assertEqual(len(self.posts), 1)
        self.assertIn("stopped", self.posts[0])

    def test_state_stops_repeat_and_failed_post_retries(self):
        self.run_check(FakeFamly(westminster_christmas()), post_ok=False)
        self.assertFalse(self.state.exists())                    # failed post: state not saved
        self.run_check(FakeFamly(westminster_christmas()))
        self.assertEqual(len(self.posts), 2)
        result = self.run_check(FakeFamly(westminster_christmas()))
        self.assertEqual((result["new"], len(self.posts)), (0, 2))  # same issue: no post

    def test_dry_run_posts_nothing(self):
        result = self.run_check(FakeFamly(westminster_christmas()), dry_run=True)
        self.assertEqual(self.posts, [])
        self.assertFalse(self.state.exists())
        self.assertIn("AATest HDWEST", result["messages"][0])


    def test_same_room_name_kept_apart_and_float_noise_ignored(self):
        row = site_row({"Room": {"m": 5}}, {"m": 10})
        twin = dict(row["data"]["attendance"]["occupancy"]["bySiteSetV2"]["sites"][0]["groupings"][0])
        twin["groupingId"] = "g2"
        row["data"]["attendance"]["occupancy"]["bySiteSetV2"]["sites"][0]["groupings"].append(twin)
        site = row["data"]["attendance"]["occupancy"]["bySiteSetV2"]["sites"][0]
        self.assertEqual(len([k for k in runner.fte_by_room(site) if k[0] != runner.NURSERY]), 2)
        self.assertEqual(runner.drops({("R", "m"): 8.5999999}, {("R", "m"): 8.6}), {})

if __name__ == "__main__":
    unittest.main()
