"""deposit-invoice-probe: read-only; prints the paid/status fields of a job's stored invoice ids."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions.deposit import probe, store


class FakeRest:
    def __init__(self, body):
        self.body, self.gets = body, []

    def get(self, path, params=None):
        self.gets.append((path, params))
        return self.body

    def __getattr__(self, name):  # post/put/patch/delete: any write fails the test
        raise AssertionError(f"write call {name}")


class InvoiceProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        mock.patch.dict(os.environ, {"DEPOSIT_STORE_PATH": str(Path(self.tmp.name) / "d.sqlite3")}).start()
        mock.patch.object(probe, "_save").start()
        self.out = []
        _, job = store.enqueue("D1")
        self.job_id = job.id
        store.update(job.id, child_id="C1", institution_id="I1", bill_payer_id="BP1")
        store.save_installments(job.id, [{"number": 1, "amount": "100.00", "on_date": "2026-12-01",
                                          "invoice_on": "2026-12-01"}])

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def set_invoice(self, invoice_id):
        store.inst_transition(self.job_id, 1, "invoice_state", store.I_DUE, store.I_SENT, invoice_id=invoice_id)

    def run_probe(self, body):
        rest = FakeRest(body)
        code = probe.invoice_probe(self.job_id, rest, out=self.out.append)
        return code, rest

    def test_found_invoice_prints_status_fields_and_saves(self):
        self.set_invoice("inv1")
        body = {"invoices": [{"invoiceId": "other", "status": "X"},
                             {"invoiceId": "inv1", "status": "PAID", "total": 100, "receiverName": "Jane",
                              "payment": {"outstandingAmount": 0}}]}
        code, rest = self.run_probe(body)
        self.assertEqual(code, 0)
        text = "\n".join(self.out)
        self.assertIn("invoice inv1 found", text)
        self.assertIn("status = 'PAID'", text)
        self.assertIn("payment.outstandingAmount = 0", text)
        self.assertNotIn("Jane", text)
        self.assertEqual(rest.gets[0][1]["billPayerIds"], "BP1")
        probe._save.assert_called_once()

    def test_list_response_and_id_key(self):
        self.set_invoice("inv1")
        self.run_probe([{"id": "inv1", "state": "OPEN"}])
        self.assertIn("state = 'OPEN'", "\n".join(self.out))

    def test_invoice_missing_from_list(self):
        self.set_invoice("inv1")
        self.run_probe({"invoices": [{"invoiceId": "inv2"}]})
        self.assertIn("invoice inv1 NOT in the list", "\n".join(self.out))

    def test_no_stored_invoice_id_reads_nothing(self):
        code, rest = self.run_probe({"invoices": []})
        self.assertEqual((code, rest.gets), (0, []))
        self.assertIn("no installment has a stored invoice id", "\n".join(self.out))

    def test_unknown_job_refused(self):
        with self.assertRaises(probe.ProbeRefused):
            probe.invoice_probe("nope", FakeRest({}), out=self.out.append)


if __name__ == "__main__":
    unittest.main()
