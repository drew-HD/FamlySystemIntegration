"""hubspot-email-restore (Drew 2026-12-11): put back emails HubSpot's Xero app blanked on/after 2026-12-10, from
property history; never overwrite a set email; only Xero/integration blanks; dry sends nothing; one PATCH each,
409 = conflict; emails never logged or in the CSV; writer guards."""

import csv
import logging
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions.hubspot_email_restore import runner
from core.hubspot import HubSpotDealWriter, HubSpotError

XERO_BLANK = {"value": "", "timestamp": "2026-12-10T15:43:20.386Z", "sourceType": "INTEGRATION",
              "sourceId": "123", "sourceLabel": "Xero"}


def old(value="a@example.com", when="2019-11-14T22:26:34Z", source="FORM"):
    return {"value": value, "timestamp": when, "sourceType": source, "sourceId": "", "sourceLabel": ""}


class FakeHub:
    def __init__(self, history, fail=None, set_later=()):
        self.history, self.fail, self.set_later = history, fail or {}, set(set_later)
        self.writes, self.reads, self.searches = [], [], []

    def search_contacts(self, filters, properties):
        self.searches.append(filters)
        return [{"id": cid} for cid in self.history]

    def contacts_email_history(self, ids):
        self.reads.append(list(ids))
        second = len(self.reads) > 1
        return {cid: (("new@x.y", []) if second and cid in self.set_later else self.history[cid])
                for cid in ids if self.history[cid] is not None}

    def write_restored_email(self, cid, value):
        self.writes.append((cid, value))
        if cid in self.fail:
            raise HubSpotError("boom", status_code=self.fail[cid])


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def run_it(self, hub, **kw):
        result = runner.run(hub, reports_dir=self.dir, sleep=lambda s: None, **kw)
        with Path(result["report"]).open() as handle:
            rows = {r["contact_id"]: r["status"] for r in csv.DictReader(handle)}
        return result, rows

    def test_decide_rules(self):
        d = runner.decide
        self.assertEqual(d("", [XERO_BLANK, old()]), ("would_restore", "a@example.com", "INTEGRATION:123:Xero"))
        self.assertEqual(d("set@x.com", [XERO_BLANK, old()])[0], "has_email")           # never overwrite
        self.assertEqual(d("", [])[0], "no_history")
        self.assertEqual(d("", [dict(XERO_BLANK, sourceType="CRM_UI"), old()])[0], "not_xero")
        self.assertEqual(d("", [dict(XERO_BLANK, sourceLabel="Other app"), old()])[0], "not_xero")
        self.assertEqual(d("", [dict(XERO_BLANK, sourceLabel=""), old()])[0], "not_xero")      # unlabelled: needs id
        self.assertEqual(d("", [dict(XERO_BLANK, sourceLabel=""), old()], source_ids=["123"])[0], "would_restore")
        self.assertEqual(d("", [dict(XERO_BLANK, sourceLabel=""), old()], source_ids=["999"])[0], "not_xero")
        self.assertEqual(d("", [dict(XERO_BLANK, timestamp="2026-12-09T23:59:59Z"), old()])[0],
                         "blanked_before_incident")
        self.assertEqual(d("", [dict(XERO_BLANK, timestamp=1796917000386), old()])[0], "would_restore")  # ms
        self.assertEqual(d("", [XERO_BLANK])[0], "no_prior_value")
        self.assertEqual(d("", [XERO_BLANK, old("not-an-email")])[0], "no_prior_value")
        self.assertEqual(d("", [old()])[0], "no_prior_value")                            # history not blank

    def test_a_value_written_during_the_incident_is_never_restored(self):
        xero_wrote = {"value": "wrong@example.com", "timestamp": "2026-12-10T15:40:00Z", "sourceType": "INTEGRATION",
                      "sourceId": "123", "sourceLabel": "Xero"}
        self.assertEqual(runner.decide("", [XERO_BLANK, xero_wrote, old()]), ("changed_during_incident", "",
                                                                            "INTEGRATION:123:Xero"))

    def test_history_sorted_by_time_and_unreadable_times_refused(self):
        self.assertEqual(runner.decide("", [old("a@example.com"), XERO_BLANK, old("b@example.com", "2018-01-01T00:00Z")]),
                         ("would_restore", "a@example.com", "INTEGRATION:123:Xero"))
        self.assertEqual(runner.decide("", [XERO_BLANK, old(when="garbage")])[0], "unreadable_history")

    def test_skips_repeated_blanks_to_the_last_real_value(self):
        self.assertEqual(runner.decide("", [XERO_BLANK, dict(XERO_BLANK), old("b@example.com")])[1], "b@example.com")

    def test_dry_run_sends_nothing_and_searches_from_the_incident(self):
        hub = FakeHub({"1": ("", [XERO_BLANK, old()]), "2": ("x@y.z", [XERO_BLANK, old()]), "3": None})
        result, rows = self.run_it(hub)
        self.assertEqual(hub.writes, [])
        self.assertEqual(rows, {"1": "would_restore", "2": "has_email", "3": "no_history"})
        self.assertIn({"propertyName": "email", "operator": "NOT_HAS_PROPERTY"}, hub.searches[0])
        since = [f for f in hub.searches[0] if f["propertyName"] == "lastmodifieddate"][0]["value"]
        self.assertEqual(since, "1796860800000")                                         # 2026-12-10 00:00 UTC
        self.assertIn("_dryrun_", result["report"])

    def test_confirm_writes_once_each_conflict_and_failure_marked(self):
        hub = FakeHub({"1": ("", [XERO_BLANK, old("a@example.com")]), "2": ("", [XERO_BLANK, old("b@example.com")]),
                       "3": ("", [XERO_BLANK, old("c@example.com")]), "4": ("", [dict(XERO_BLANK, sourceType="CRM_UI"),
                                                                                 old()])},
                      fail={"2": 409, "3": 500})
        _, rows = self.run_it(hub, confirm=True)
        self.assertEqual(hub.writes, [("1", "a@example.com"), ("2", "b@example.com"), ("3", "c@example.com")])
        self.assertEqual(rows, {"1": "restored", "2": "conflict", "3": "failed", "4": "not_xero"})

    def test_email_set_after_the_plan_is_left_alone(self):
        hub = FakeHub({"1": ("", [XERO_BLANK, old()]), "2": ("", [XERO_BLANK, old("b@example.com")])}, set_later={"1"})
        _, rows = self.run_it(hub, confirm=True)
        self.assertEqual(hub.writes, [("2", "b@example.com")])
        self.assertEqual(rows, {"1": "has_email", "2": "restored"})

    def test_history_read_in_batches_of_100(self):
        hub = FakeHub({str(i): ("", [XERO_BLANK, old()]) for i in range(250)})
        self.run_it(hub)
        self.assertEqual([len(r) for r in hub.reads], [100, 100, 50])

    def test_emails_never_logged_or_in_the_csv(self):
        hub = FakeHub({"1": ("", [XERO_BLANK, old("secret@example.com")]),
                       "2": ("", [XERO_BLANK, old("other@example.com")])}, fail={"2": 409})
        with self.assertLogs("actions.hubspot_email_restore.runner", logging.INFO) as logs:
            result, _ = self.run_it(hub, confirm=True)
        text = "\n".join(logs.output) + Path(result["report"]).read_text()
        self.assertNotIn("@example.com", text)


class WriterGuardTests(unittest.TestCase):
    def writer(self):
        w = HubSpotDealWriter.__new__(HubSpotDealWriter)
        w._call = mock.Mock(return_value={})
        return w

    def test_one_patch_of_email_only_never_retried(self):
        w = self.writer()
        w.write_restored_email("42", " a@example.com ")
        w._call.assert_called_once_with("PATCH", "/crm/v3/objects/contacts/42",
                                        json_body={"properties": {"email": "a@example.com"}}, attempts=1)

    def test_blank_or_malformed_refused(self):
        w = self.writer()
        for bad in ("", "  ", None, "no-at-sign"):
            with self.assertRaises(ValueError):
                w.write_restored_email("42", bad)
        w._call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
