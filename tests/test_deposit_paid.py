"""Deposit paid -> famly_deposit_status = deposit_paid: once, live only, never overwritten. Fakes only.

    python -m unittest tests.test_deposit_paid -q
"""

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from actions.deposit import famly, store, worker

LONDON = ZoneInfo("Europe/London")
DEAL, CHILD, BP, INST = "111", "child-1", "bp-1", "inst-city"


class FakeHub:
    def __init__(self):
        self.statuses, self.fail = [], False

    def write_deposit_status(self, deal_id, value):
        if self.fail:
            raise RuntimeError("hubspot down")
        self.statuses.append((deal_id, value))

    def get_deposit_deal(self, deal_id):
        return {"child_first_name": "Ada", "child_last_name": "Test"}


class FakeRest:
    def __init__(self):
        self.payments, self.next = [], None

    def get(self, path, params=None):
        assert path == "/v2/invoicing/payments", path
        assert params["billPayerIds"] == BP
        return {"payments": [dict(p) for p in self.payments], "next": self.next,
                "billPayers": [{"IBAN": "GB00SECRET", "name": "Parent Name"}]}


class FakeNotifier:
    def __init__(self):
        self.notices = []

    def notice(self, text, deal_id=None):
        self.notices.append(text)
        return True


def pay(amount, day="2026-12-05", **over):
    p = {"id": f"p{amount}{day}", "amount": amount, "date": day, "confirmed": True,
         "transactionStatus": "COMPLETED", "deletedAt": None, "IBAN": "GB00SECRET"}
    p.update(over)
    return p


class PaidTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        mock.patch.dict(os.environ, {"DEPOSIT_STORE_PATH": str(Path(self.tmp.name) / "d.sqlite3"),
                                     "DEPOSIT_MODE": "live"}).start()
        self.hub, self.rest, self.note = FakeHub(), FakeRest(), FakeNotifier()
        _, job = store.enqueue(DEAL)
        self.job_id = job.id
        store.update(job.id, child_id=CHILD, institution_id=INST, bill_payer_id=BP)
        store.save_installments(job.id, [
            {"number": 1, "amount": "750.00", "on_date": "2026-12-03", "invoice_on": "2026-12-03"},
            {"number": 2, "amount": "375.00", "on_date": "2027-01-01", "invoice_on": "2027-01-01"},
            {"number": 3, "amount": "375.00", "on_date": "2027-02-01", "invoice_on": None}])
        store.inst_transition(job.id, 1, "invoice_state", store.I_DUE, store.I_SENT, invoice_id="inv1")
        store.update(job.id, status=store.DONE)  # a done job is still checked

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def sweep(self, day=10):
        w = worker.Worker(self.hub, self.rest, None, None, self.note, now=datetime(2026, 12, day, 10, tzinfo=LONDON))
        return w.run_once()

    def paid_writes(self):
        return [s for s in self.hub.statuses if s[1] == "deposit_paid"]

    def test_paid_writes_once_across_sweeps(self):
        self.rest.payments = [pay(500), pay(250.0, "2026-12-06")]
        self.assertEqual(self.sweep()["paid"], 1)
        self.sweep()
        self.sweep()
        self.assertEqual(self.paid_writes(), [(DEAL, "deposit_paid")])
        self.assertEqual(store.installments(self.job_id)[0].paid_state, store.PAID_WRITTEN)

    def test_part_payment_writes_nothing(self):
        self.rest.payments = [pay(749.99)]
        self.sweep()
        self.assertEqual(self.hub.statuses, [])

    def test_ignored_payments(self):
        self.rest.payments = [pay(750, "2026-12-02"), pay(750, confirmed=False),
                              pay(750, transactionStatus="FAILED"), pay(750, deletedAt="2026-12-06T10:00:00Z"),
                              pay(749, "2026-12-03")]
        self.sweep()
        self.assertEqual(self.hub.statuses, [])
        self.rest.payments.append(pay(1, "2026-12-07"))
        self.sweep()
        self.assertEqual(self.paid_writes(), [(DEAL, "deposit_paid")])

    def test_failed_write_retried_next_sweep(self):
        self.rest.payments = [pay(750)]
        self.hub.fail = True
        self.sweep()
        self.assertEqual(store.installments(self.job_id)[0].paid_state, store.PAID_NONE)
        self.hub.fail = False
        self.sweep()
        self.assertEqual(self.paid_writes(), [(DEAL, "deposit_paid")])

    def test_refund_after_paid_flags_once_and_leaves_hubspot(self):
        self.rest.payments = [pay(750)]
        self.sweep()
        self.rest.payments = [pay(750, deletedAt="2026-12-08T09:00:00Z")]
        self.sweep()
        self.sweep()
        self.assertEqual(len(self.note.notices), 1)
        self.assertIn("Ada", self.note.notices[0])
        self.assertIn(DEAL, self.note.notices[0])
        self.assertEqual(self.hub.statuses, [(DEAL, "deposit_paid")])
        self.assertEqual(store.installments(self.job_id)[0].paid_state, store.PAID_FLAGGED)

    def test_later_hold_does_not_overwrite_deposit_paid(self):
        self.rest.payments = [pay(750)]
        self.sweep()
        w = worker.Worker(self.hub, self.rest, None, None, self.note, now=datetime(2026, 12, 10, tzinfo=LONDON))
        w.hold(store.get(self.job_id), "invoice_outcome_unknown")
        w.status(store.get(self.job_id), "deposit_added")
        self.assertEqual(self.hub.statuses, [(DEAL, "deposit_paid")])
        self.assertTrue(self.note.notices)  # the hold still goes to Slack

    def test_only_installment_one_and_sent_invoices(self):
        self.rest.payments = [pay(5000)]
        with store._open() as c:
            c.execute("UPDATE deposit_installments SET invoice_state='sent', invoice_id='inv2' WHERE number=2")
            c.execute("UPDATE deposit_installments SET invoice_state='sending' WHERE number=1")
        self.sweep()
        self.assertEqual(self.hub.statuses, [])

    def test_dry_and_off_write_nothing(self):
        self.rest.payments = [pay(750)]
        for mode in ("dry", "off"):
            with mock.patch.dict(os.environ, {"DEPOSIT_MODE": mode}):
                self.sweep()
        self.assertEqual(self.hub.statuses, [])
        self.assertEqual(store.installments(self.job_id)[0].paid_state, store.PAID_NONE)

    def test_old_invoice_and_paged_list_skipped(self):
        self.rest.payments = [pay(750)]
        self.sweep(day=10)
        self.assertEqual(len(self.paid_writes()), 1)
        # a second deal: invoice older than the look-back is not checked; a paged list never decides
        _, job = store.enqueue("222")
        store.update(job.id, child_id="c2", institution_id=INST, bill_payer_id=BP, status=store.DONE)
        store.save_installments(job.id, [{"number": 1, "amount": "10", "on_date": "2026-08-01",
                                          "invoice_on": "2026-08-01"}])
        store.inst_transition(job.id, 1, "invoice_state", store.I_DUE, store.I_SENT, invoice_id="old")
        self.rest.next = "cursor"
        self.sweep()
        self.assertEqual(len(self.paid_writes()), 1)

    def test_payment_rows_keep_no_bank_or_name_fields(self):
        self.rest.payments = [pay(750)]
        rows = famly.list_payments(self.rest, INST, BP)
        self.assertEqual(set(rows[0]), set(famly.PAYMENT_FIELDS))
        with self.assertLogs("actions.deposit.worker", "INFO") as logs:
            self.sweep()
        self.assertNotIn("SECRET", "\n".join(logs.output))
        self.assertNotIn("Ada", "\n".join(logs.output))

    def sibling(self, deal_id="222", amount="500.00", day="2026-12-04"):
        _, job = store.enqueue(deal_id)
        store.update(job.id, child_id="child-2", institution_id=INST, bill_payer_id=BP, status=store.DONE)
        store.save_installments(job.id, [{"number": 1, "amount": amount, "on_date": day, "invoice_on": day}])
        store.inst_transition(job.id, 1, "invoice_state", store.I_DUE, store.I_SENT, invoice_id="inv-sib")
        return job.id

    def test_siblings_sharing_a_payer_need_both_deposits(self):
        self.sibling()
        self.rest.payments = [pay(750)]          # covers either deposit alone, not both
        self.sweep()
        self.assertEqual(self.hub.statuses, [])
        self.rest.payments.append(pay(500, "2026-12-06"))
        self.sweep()
        self.assertEqual(sorted(self.paid_writes()), [(DEAL, "deposit_paid"), ("222", "deposit_paid")])

    def test_siblings_refund_flags_both(self):
        self.sibling()
        self.rest.payments = [pay(1250)]
        self.sweep()
        self.rest.payments = [pay(800)]
        self.sweep()
        self.assertEqual(len(self.note.notices), 2)
        self.assertEqual(len(self.paid_writes()), 2)

    def test_new_sibling_invoice_is_not_a_refund(self):
        self.rest.payments = [pay(750)]
        self.sweep()
        self.sibling(day="2026-12-09")           # B's deposit invoiced after A was marked paid
        self.sweep()
        self.assertEqual(self.note.notices, [])
        self.assertEqual(self.paid_writes(), [(DEAL, "deposit_paid")])
        self.rest.payments.append(pay(500, "2026-12-09"))
        self.sweep()
        self.assertEqual(sorted(self.paid_writes()), [(DEAL, "deposit_paid"), ("222", "deposit_paid")])

    def test_backfill_status_write_respects_paid(self):
        self.rest.payments = [pay(750)]
        self.sweep()
        self.assertTrue(store.deal_paid(DEAL))
        self.assertFalse(store.deal_paid("999"))

    def test_old_store_file_gets_the_column(self):
        path = Path(self.tmp.name) / "old.sqlite3"
        import sqlite3
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE deposit_installments (job_id TEXT NOT NULL, number INTEGER NOT NULL, amount TEXT "
                  "NOT NULL, on_date TEXT NOT NULL, invoice_on TEXT, deposit_state TEXT NOT NULL DEFAULT 'pending', "
                  "deposit_id TEXT, invoice_state TEXT NOT NULL DEFAULT 'none', invoice_id TEXT, "
                  "PRIMARY KEY (job_id, number))")
        c.execute("INSERT INTO deposit_installments (job_id, number, amount, on_date) VALUES ('j', 1, '1', 'x')")
        c.commit()
        c.close()
        with mock.patch.dict(os.environ, {"DEPOSIT_STORE_PATH": str(path)}):
            self.assertEqual(store.installments("j")[0].paid_state, store.PAID_NONE)


if __name__ == "__main__":
    unittest.main()
