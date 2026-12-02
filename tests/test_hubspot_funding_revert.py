"""hubspot-funding-start-revert: only changes made in the 2026-12-02 nightly window that moved the funding start to
the child's start date are put back, only while the value is unchanged since, only to an earlier date; dry run
writes nothing; one failure does not stop the rest; never retried. Fakes only; made-up dates."""

import csv
import tempfile
import unittest
from datetime import date
from pathlib import Path

from actions.hubspot_check import revert
from tests.test_hubspot_check import FakeHubSpot, FakeWriter, funded, h

OURS = "2026-12-02T03:00:41Z"
OLD = "2025-01-01T09:00:00Z"


def moved(earlier="2024-09-01", start="2025-01-06", stamp=OURS, extra=()):
    return {"funding_start_date": h(*extra, (stamp, start), (OLD, earlier))}


class RevertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_revert(self, hub, confirm, writer):
        return revert.run(hub, confirm=confirm, writer=writer, reports_dir=self.dir, today=date(2026, 12, 2))

    def hub(self):
        history = {
            "a": moved(),                                                       # restore to 2024-09-01
            "b": moved(earlier="2024-12-15"),                                   # restore to 2024-12-15
            "edited": moved(extra=[("2026-12-02T09:00:00Z", "2024-10-01")]),    # changed since: leave alone
            "resaved": moved(extra=[("2026-12-02T09:00:00Z", "2025-01-06")]),   # same value since: restore
            "other_day": moved(stamp="2026-12-01T03:00:00Z"),                   # outside the window
            "not_start": {"funding_start_date": h((OURS, "2025-02-01"), (OLD, "2024-09-01"))},
            "first": {"funding_start_date": h((OURS, "2025-01-06"))},           # no earlier value
            "later_before": moved(earlier="2025-04-01"),                        # earlier value not earlier
            "untouched": {"funding_start_date": h((OLD, "2024-09-01"))},
        }
        current = {d: history[d]["funding_start_date"][0]["value"] for d in history}
        deals = [funded(d, funding_start_date=current[d]) for d in history] + [funded("bad")]
        return FakeHubSpot(deals, history)

    def rows(self, result):
        with open(result["report"], encoding="utf-8") as handle:
            return {r["deal_id"]: r for r in csv.DictReader(handle)}

    def test_dry_run_lists_and_writes_nothing(self):
        writer = FakeWriter()
        result = self.run_revert(self.hub(), confirm=False, writer=writer)
        self.assertEqual(writer.writes, [])
        rows = self.rows(result)
        self.assertEqual({d for d, r in rows.items() if r["status"] == revert.WOULD_RESTORE}, {"a", "b", "resaved"})
        self.assertEqual(rows["a"]["restore_to"], "2024-09-01")
        self.assertEqual(rows["edited"]["status"], revert.CHANGED_SINCE)
        self.assertEqual(rows["first"]["status"], revert.NO_EARLIER)
        self.assertEqual(rows["later_before"]["status"], revert.NO_EARLIER)
        self.assertEqual(rows["bad"]["status"], revert.HISTORY_FAILED)
        for d in ("other_day", "not_start", "untouched"):
            self.assertNotIn(d, rows)
        self.assertIn("_dryrun_", result["report"])
        self.assertNotIn("Testchild", Path(result["report"]).read_text(encoding="utf-8"))

    def test_confirm_writes_once_each_and_a_failure_does_not_stop_the_rest(self):
        writer = FakeWriter(fail={"b"})
        result = self.run_revert(self.hub(), confirm=True, writer=writer)
        self.assertEqual(sorted(writer.writes), [("a", "2024-09-01"), ("resaved", "2024-09-01")])
        rows = self.rows(result)
        self.assertEqual(rows["b"]["status"], revert.FAILED)
        self.assertEqual(rows["a"]["status"], revert.RESTORED)
        self.assertEqual(result["counts"][revert.RESTORED], 2)

    def test_epoch_values_and_window_edges(self):
        # HubSpot may give dates as epoch ms; the window is 02:55-03:15 UTC on 2026-12-02 inclusive
        history = {"epoch": moved(earlier="1725148800000", start="1736121600000", stamp="2026-12-02T02:55:00Z"),
                   "late": moved(stamp="2026-12-02T03:15:01Z")}
        hub = FakeHubSpot([funded("epoch", funding_start_date="2025-01-06"), funded("late")], history)
        writer = FakeWriter()
        rows = self.rows(self.run_revert(hub, confirm=True, writer=writer))
        self.assertEqual(writer.writes, [("epoch", "2024-09-01")])
        self.assertNotIn("late", rows)

    def test_start_date_changed_since_the_run_still_matches_the_start_at_run_time(self):
        history = moved()
        history["actual_start_date_1"] = h(("2026-12-02T10:00:00Z", "2025-02-03"), (OLD, "2025-01-06"))
        hub = FakeHubSpot([funded("s", actual_start_date_1="2025-02-03", funding_start_date="2025-01-06")],
                          {"s": history})
        writer = FakeWriter()
        self.run_revert(hub, confirm=True, writer=writer)
        self.assertEqual(writer.writes, [("s", "2024-09-01")])

    def test_closed_deals_are_not_read(self):
        hub = FakeHubSpot([funded("gone", stage="left")], {"gone": moved()})
        writer = FakeWriter()
        result = self.run_revert(hub, confirm=True, writer=writer)
        self.assertEqual((writer.writes, result["deals"]), ([], 0))


if __name__ == "__main__":
    unittest.main()
