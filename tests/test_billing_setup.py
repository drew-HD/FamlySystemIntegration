"""Automatic invoicing (billing setup): the guard, batching, send-once, the backfill and the worker hook."""

import argparse
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions.billing_setup import cli, runner
from actions.onboard import store
from core.client import GraphQLError, GraphQLHTTPError
from actions.adhoc import store as adhoc_store
from tests.test_adhoc_new_child import NewChildCase
from tests.test_onboard_bill_payer import BPCase

ID1 = "edd1d181-d472-47fa-abbf-853ad1329e71"


def ids(n):
    return [f"00000000-0000-0000-0000-{i:012d}" for i in range(n)]


class FakeInternal:
    def __init__(self, replies=None):
        self.calls = []
        self.replies = list(replies or [])

    def execute(self, query_path, variables, operation_name):
        self.calls.append((operation_name, variables, Path(query_path).read_text()))
        reply = self.replies.pop(0) if self.replies else True
        if isinstance(reply, Exception):
            raise reply
        if reply is True:
            return {"data": {"finance": {"invoices": {"automaticInvoicing": {
                "updateBillPayerSetups": {"success": True}}}}}}
        return reply


class RunnerTests(unittest.TestCase):
    def test_the_document_and_variables_are_exactly_the_captured_request(self):
        client = FakeInternal()
        result = runner.enable(client, [ID1])
        self.assertEqual(result.on, [ID1])
        op, variables, text = client.calls[0]
        self.assertEqual(op, "UpdateBillingSetups")
        self.assertEqual(variables, {"billPayerIds": [ID1], "invoicingOccurrence": "MONTHLY",
                                     "sendInvoicesAutomatically": True})
        runner.assert_mutation(text)

    def test_the_guard_refuses_any_other_mutation(self):
        for bad in ("mutation X($a: A) { billPayers { delete(ids: $a) { ok } } }",
                    "mutation X($a: A) { finance { invoices { createInvoice(input: $a) { ok } } } }",
                    "query X { a } mutation Y($a: A) { updateBillPayerSetups(billPayerIds: $a) { success } }"):
            with self.assertRaises(AssertionError):
                runner.assert_mutation(bad)

    def test_batches_of_25_each_sent_once_and_duplicates_and_bad_ids_dropped(self):
        client = FakeInternal()
        result = runner.enable(client, ids(60) + ids(3) + ["not an id", None])
        self.assertEqual([len(c[1]["billPayerIds"]) for c in client.calls], [25, 25, 10])
        self.assertEqual(len(result.on), 60)
        self.assertEqual(result.invalid, ["not an id"])

    def test_a_failed_batch_is_unconfirmed_and_never_resent(self):
        replies = [GraphQLHTTPError("x", 500, ""), GraphQLError("x", []), TimeoutError(),
                   {"data": {"finance": None}}, True]
        client = FakeInternal(replies)
        result = runner.enable(client, ids(5), batch_size=1)
        self.assertEqual(len(client.calls), 5)
        self.assertEqual(len(result.unconfirmed), 4)
        self.assertEqual(len(result.on), 1)
        self.assertEqual(result.errors, ["http_500", "graphql_errors", "TimeoutError", "no_success"])

    def test_after_stage_only_runs_when_switched_on_and_the_stage_succeeded(self):
        stage = mock.Mock(code="bill_payer_created", bill_payer_id=ID1)
        client = FakeInternal()
        with mock.patch.dict(os.environ, {"BILL_PAYER_AUTO_INVOICING": "off"}):
            self.assertIsNone(runner.after_stage(client, stage, {"bill_payer_created"}))
        with mock.patch.dict(os.environ, {"BILL_PAYER_AUTO_INVOICING": "on"}):
            self.assertIsNone(runner.after_stage(client, mock.Mock(code="bill_payer_write_rejected",
                                                                   bill_payer_id=None), {"bill_payer_created"}))
            self.assertEqual(client.calls, [])
            self.assertEqual(runner.after_stage(client, stage, {"bill_payer_created"}), runner.ON)
            self.assertEqual(runner.after_stage(None, stage, {"bill_payer_created"}), runner.UNCONFIRMED)


class BackfillTests(unittest.TestCase):
    def setUp(self):
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def args(self, **kw):
        base = {"confirm": False, "ids": None, "sites": None, "out": None}
        base.update(kw)
        return argparse.Namespace(**base)

    def test_dry_run_sends_nothing(self):
        client = FakeInternal()
        self.assertEqual(cli.run(self.args(ids=",".join(ids(3))), None, client), 0)
        self.assertEqual(client.calls, [])

    def test_confirm_sends_every_site_and_writes_an_ids_only_report(self):
        client = FakeInternal([True, GraphQLHTTPError("x", 400, "")])
        sites = {"HDCW": {"institutionId": "i1"}, "HDWEST": {"institutionId": "i2"}}
        payers = {"i1": ids(25), "i2": ids(30)[25:]}
        rows = lambda site_ids, public: [mock.Mock(id=i) for i in payers[site_ids[0]]]  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(cli.catalogue, "load_sites", return_value=sites), \
                mock.patch("actions.pull_roster.runner.fetch_bill_payers", side_effect=rows):
            out = Path(tmp) / "r.csv"
            code = cli.run(self.args(confirm=True, out=str(out)), object(), client)
            lines = out.read_text().splitlines()
        self.assertEqual(code, 1)                                    # one batch unconfirmed
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(lines[0], "site,bill_payer_id,outcome")
        self.assertEqual(sum(l.endswith(",on") for l in lines), 25)
        self.assertEqual(sum(l.endswith(",unconfirmed") for l in lines), 5)


class OnboardHookTests(BPCase):
    def setUp(self):
        super().setUp()
        self.internal = FakeInternal()
        self.deps.internal = self.internal
        os.environ["BILL_PAYER_AUTO_INVOICING"] = "on"
        self.addCleanup(os.environ.pop, "BILL_PAYER_AUTO_INVOICING", None)

    def test_a_created_payer_gets_automatic_invoicing(self):
        result = self.run_through()
        self.assertEqual(result["status"], store.DONE)
        self.assertEqual(self.internal.calls[0][1]["billPayerIds"], ["bp-1"])
        self.assertIn("autoinvoice:bill_payer_autoinvoice_on", self.job().outcomes)

    def test_a_failed_update_is_a_flag_and_the_job_still_finishes(self):
        self.internal.replies = [GraphQLHTTPError("x", 500, "")]
        result = self.run_through()
        self.assertEqual(result["status"], store.DONE)
        self.assertEqual(len(self.internal.calls), 1)
        self.assertIn("bill_payer_autoinvoice_unconfirmed", self.done_codes())

    def test_switched_off_nothing_is_sent(self):
        os.environ["BILL_PAYER_AUTO_INVOICING"] = "off"
        self.run_through()
        self.assertEqual(self.internal.calls, [])


class AdhocHookTests(NewChildCase):
    def test_the_ad_hoc_payer_gets_automatic_invoicing(self):
        internal = FakeInternal()
        original = self.deps
        self.deps = lambda plans: _with(original(plans), internal)
        with mock.patch.dict(os.environ, {"BILL_PAYER_AUTO_INVOICING": "on"}):
            job, _ = self.go()
            self.assertEqual(internal.calls[0][1]["billPayerIds"], ["bp1"])
            self.assertIn("autoinvoice:bill_payer_autoinvoice_on", job.outcomes)
            self.assertEqual(job.status, adhoc_store.DONE)


def _with(deps, internal):
    deps.internal = internal
    return deps


if __name__ == "__main__":
    unittest.main()
