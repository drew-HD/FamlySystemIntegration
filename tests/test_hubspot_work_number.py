"""hubspot-work-number-migrate (Drew 2026-12-03): copy work_contact_number -> work_number where empty; never
overwrite a different number; dry sends nothing; batches of 100 sent once; CSV ids only; writer guards."""

import csv
import logging
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions.hubspot_work_number import runner
from core.hubspot import HubSpotDealWriter, HubSpotError


class FakeHub:
    def __init__(self, contacts, fail_batches=(), drop=()):
        self.contacts, self.fail_batches, self.drop = contacts, set(fail_batches), set(drop)
        self.batches, self.searches = [], []

    def search_contacts(self, filters, properties):
        self.searches.append((filters, properties))
        return [dict(c) for c in self.contacts]

    def write_work_numbers(self, values):
        self.batches.append(dict(values))
        if len(self.batches) in self.fail_batches:
            raise HubSpotError("boom", status_code=500)
        return set(values) - self.drop


def contact(cid, old, new=""):
    return {"id": cid, "work_contact_number": old, "work_number": new}


class MigrateTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def report(self, result):
        return {r["contact_id"]: r["status"] for r in csv.DictReader(Path(result["report"]).open())}

    def test_dry_run_plans_and_sends_nothing(self):
        hub = FakeHub([contact("1", "020 7946 0000"), contact("2", "ext 5 at office"),
                       contact("3", "02079460000", "+44 20 7946 0000"), contact("4", "020 7946 0000", "07700900123"),
                       contact("5", "  ")])
        result = runner.run(hub, reports_dir=self.dir)
        self.assertEqual(hub.batches, [])
        self.assertEqual(self.report(result), {"1": "would_copy", "2": "skipped_unnormalised",
                                               "3": "already_same", "4": "conflict"})
        self.assertEqual(hub.searches[0][0], [{"propertyName": "work_contact_number", "operator": "HAS_PROPERTY"}])
        self.assertIn("_dryrun_", result["report"])

    def test_confirm_copies_only_empty_ones_normalised_never_overwrites(self):
        hub = FakeHub([contact("1", "020 7946 0000"), contact("2", "ext 5"), contact("4", "02079460000", "0770")])
        result = runner.run(hub, confirm=True, reports_dir=self.dir)
        self.assertEqual(hub.batches, [{"1": "+442079460000"}])        # unnormalised never sent
        self.assertEqual(self.report(result), {"1": "copied", "2": "skipped_unnormalised", "4": "conflict"})

    def test_only_unnormalised_numbers_sends_nothing(self):
        hub = FakeHub([contact("1", "ext 5"), contact("2", "0207")])
        result = runner.run(hub, confirm=True, reports_dir=self.dir)
        self.assertEqual(hub.batches, [])
        self.assertEqual(set(self.report(result).values()), {"skipped_unnormalised"})

    def test_a_failed_batch_logs_its_http_status(self):
        hub = FakeHub([contact("1", "020 7946 0000")], fail_batches={1})
        with self.assertLogs("actions.hubspot_work_number.runner", logging.WARNING) as logs:
            runner.run(hub, confirm=True, reports_dir=self.dir)
        self.assertIn("HTTP 500", "\n".join(logs.output))

    def test_batches_of_100_each_sent_once_failures_and_partial_answers_marked(self):
        hub = FakeHub([contact(str(i), "020 7946 0000") for i in range(250)], fail_batches={2}, drop={"7"})
        result = runner.run(hub, confirm=True, reports_dir=self.dir)
        self.assertEqual([len(b) for b in hub.batches], [100, 100, 50])
        statuses = self.report(result)
        self.assertEqual(statuses["7"], "failed")                       # left out of HubSpot's 207 answer
        self.assertEqual(sum(1 for s in statuses.values() if s == "failed"), 101)
        self.assertEqual(sum(1 for s in statuses.values() if s == "copied"), 149)

    def test_numbers_never_logged_or_in_the_csv(self):
        hub = FakeHub([contact("1", "020 7946 0000")])
        with self.assertLogs("actions.hubspot_work_number.runner", logging.INFO) as logs:
            result = runner.run(hub, confirm=True, reports_dir=self.dir)
        text = "\n".join(logs.output) + Path(result["report"]).read_text()
        for chunk in ("7946", "020", "+44"):
            self.assertNotIn(chunk, text)


class WriterTests(unittest.TestCase):
    def test_write_work_numbers_guards_and_sends_one_batch_once(self):
        session = mock.Mock()
        session.post.return_value = mock.Mock(status_code=207, headers={},
                                              json=lambda: {"results": [{"id": "1"}], "errors": [{}]})
        writer = HubSpotDealWriter(token="t", session=session, sleep=lambda s: None)
        for bad in ({}, {"1": " "}, {str(i): "x" for i in range(101)}):
            with self.subTest(n=len(bad)), self.assertRaises(ValueError):
                writer.write_work_numbers(bad)
        self.assertEqual(session.post.call_count, 0)
        self.assertEqual(writer.write_work_numbers({"1": " 020 ", "2": "x"}), {"1"})
        args, kwargs = session.post.call_args
        self.assertTrue(args[0].endswith("/crm/v3/objects/contacts/batch/update"))
        self.assertEqual(kwargs["json"]["inputs"][0], {"id": "1", "properties": {"work_number": "020"}})
        session.post.reset_mock()
        session.post.return_value = mock.Mock(status_code=500, headers={})
        with self.assertRaises(HubSpotError):
            writer.write_work_numbers({"1": "x"})
        self.assertEqual(session.post.call_count, 1)                    # never retried

    def test_search_contacts_follows_paging(self):
        session = mock.Mock()
        pages = [{"results": [{"id": 1, "properties": {"work_number": ""}}], "paging": {"next": {"after": "a"}}},
                 {"results": [{"id": 2, "properties": {}}]}]
        session.post.side_effect = [mock.Mock(status_code=200, headers={}, json=lambda p=p: p) for p in pages]
        client = HubSpotDealWriter(token="t", session=session, sleep=lambda s: None)
        found = client.search_contacts([{"propertyName": "x", "operator": "HAS_PROPERTY"}], ["x"])
        self.assertEqual([f["id"] for f in found], ["1", "2"])
        self.assertEqual(session.post.call_args_list[1][1]["json"]["after"], "a")


if __name__ == "__main__":
    unittest.main()
