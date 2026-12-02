"""Ad hoc invoice after a verified booking (Drew, 2026-12-02): preview for the Sunday after the last booked session, sent only when the
preview total is exactly the approved total, never sent twice, gated by ADHOC_INVOICE=on, then the deal moves to
Invoice Sent (one request; a failure is a problem). Fakes only; made-up ids and money."""

import os
import unittest
from datetime import date
from unittest import mock

from actions.adhoc import approval, cli_invoice, deal_writeback, invoice, store, worker
from actions.adhoc import writes as writes_mod
from core import hubspot as hs
from integrations import slack
from tests.test_adhoc_worker import Case, FakeWrites, plan

TODAY = date(2026, 12, 2)            # the plan books Mon 2026-12-28: the period is Sunday 2027-01-03


class FakeGql:
    def __init__(self, preview_total="75.00", preview_ok=True, persist=None, previews=1):
        self.calls, self.preview_total, self.preview_ok, self.persist, self.previews = [], preview_total, preview_ok, persist, previews

    def execute(self, query_path, variables, operation_name):
        self.calls.append(variables)
        if variables["mode"] == "Preview":
            item = ({"__typename": "InvoiceSuccess", "invoice": {"invoiceId": None, "total": self.preview_total}}
                    if self.preview_ok else {"__typename": "InvoiceError", "errors": [{"code": "x"}]})
            return {"data": {"finance": {"invoices": {"create": {"invoices": [item] * self.previews}}}}}
        if isinstance(self.persist, Exception):
            raise self.persist
        return self.persist or {"data": {"finance": {"invoices": {"create": {"invoices": [
            {"__typename": "InvoiceSuccess", "invoice": {"invoiceId": "inv-1", "total": self.preview_total}}]}}}}}

    def modes(self):
        return [v["mode"] for v in self.calls]


class FakeDealWriter:
    def __init__(self, stage=deal_writeback.STAGE_INVOICE_SENT):
        self.stage, self.moved = stage, []

    def set_invoice_sent(self, deal_id):
        self.moved.append(deal_id)
        return self.stage

    def set_plan_status(self, *a):
        return "status_written"


class InvoiceDayTests(unittest.TestCase):
    def test_the_sunday_after_the_last_booked_session(self):
        def day(*dates):
            return invoice.invoice_day({"bookings": [{"date": d} for d in dates]})
        self.assertEqual(day("2027-01-11", "2026-12-28", "2027-01-05"), date(2027, 1, 17))   # unordered: the last
        self.assertEqual(day("2027-01-09"), date(2027, 1, 10))                              # Saturday
        self.assertEqual(day("2027-01-10"), date(2027, 1, 17))                              # Sunday: the next one
        for bad in ({"bookings": []}, {}, {"bookings": [{"date": "soon"}]}, {"bookings": [{}]}):
            self.assertIsNone(invoice.invoice_day(bad))


class InvoiceCase(Case):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"ADHOC_MODE": "live", "ADHOC_INVOICE": "on"})
        patcher.start()
        self.addCleanup(patcher.stop)
        payer = mock.patch.object(invoice.deposit_reads, "the_bill_payer", side_effect=self.payer)
        payer.start()
        self.addCleanup(payer.stop)
        self.payer_answer = ("bp-1", None)

    def payer(self, public, institution_id, child_id):
        self.payer_calls = (institution_id, child_id)
        return self.payer_answer

    def go(self, gql=None, book=None, p=None, deal_writer=None):
        self.gql = gql or FakeGql()
        self.dw = deal_writer or FakeDealWriter()
        writes = FakeWrites(book=book)
        p = p or plan()
        store.enqueue("1", "live")
        deps = self.deps(p)
        deps.writes, deps.internal, deps.deal_writer = writes, self.gql, self.dw
        deps.invoice_writer, deps.today = invoice.InvoiceWriter(self.gql), lambda: TODAY
        worker.run_once(deps)
        approval.handle_click(slack.ACTION_ADHOC_APPROVE, self.notifier.value(), "u")
        worker.run_once(deps)
        return store.latest_for_deal("1")


class InvoiceTests(InvoiceCase):
    def test_sent_when_the_preview_equals_the_approved_total_then_the_deal_moves(self):
        job = self.go()
        self.assertEqual(self.gql.modes(), ["Preview", "Persist"])
        persist = self.gql.calls[1]
        self.assertEqual((persist["range"], persist["invoiceDate"], persist["dueDate"], persist["notify"]),
                         ({"from": "2027-01-03", "to": "2027-01-03"}, "2026-12-02", "2026-12-09", True))
        self.assertEqual(persist["requests"], [{"billPayerId": "bp-1"}])
        self.assertEqual(self.payer_calls, ("inst-cw", "c1"))
        self.assertEqual((job.status, job.invoice_state, job.invoice_id), (store.DONE, "sent", "inv-1"))
        self.assertEqual(self.dw.moved, ["1"])
        self.assertIn("invoice:invoice_sent", job.outcomes)
        self.assertIn("Invoice sent to the bill payer: £75.00 · Deal moved to Invoice Sent.", self.notifier.sent[-1]["text"])

    def test_the_approval_message_says_an_invoice_will_be_sent(self):
        store.enqueue("1", "live")
        worker.run_once(self.deps(plan()))
        self.assertIn("Invoice: £75.00 will be sent", self.notifier.sent[0]["text"])
        with mock.patch.dict(os.environ, {"ADHOC_INVOICE": "off"}):
            store.enqueue("2", "live")
            worker.run_once(self.deps(dict(plan(), dealId="2")))
        self.assertNotIn("Invoice:", self.notifier.sent[-1]["text"])

    def test_discounted_total_must_match_exactly(self):
        p = plan(discount=("0.05", "3.75"))                         # to pay 71.25
        job = self.go(gql=FakeGql(preview_total="71.25"), p=p)
        self.assertEqual((self.gql.modes(), job.invoice_state), (["Preview", "Persist"], "sent"))

    def test_a_preview_that_differs_by_a_penny_or_has_other_items_sends_nothing(self):
        for total in ("75.01", "150.00", "74.99"):
            with self.subTest(total=total):
                store._reset_for_tests()
                job = self.go(gql=FakeGql(preview_total=total))
                self.assertEqual(self.gql.modes(), ["Preview"])
                self.assertEqual((job.status, job.invoice_state), (store.NEEDS_REVIEW, None))
                self.assertIn(invoice.MISMATCH, job.last_error_code)
                self.assertEqual(self.dw.moved, [])

    def test_a_failed_or_double_preview_sends_nothing(self):
        for gql in (FakeGql(preview_ok=False), FakeGql(previews=2)):
            with self.subTest():
                store._reset_for_tests()
                job = self.go(gql=gql)
                self.assertEqual((self.gql.modes(), job.status), (["Preview"], store.NEEDS_REVIEW))

    def test_no_or_two_bill_payers_sends_nothing(self):
        for answer in ((None, "bill_payer_missing"), (None, "bill_payer_ambiguous")):
            with self.subTest(answer=answer):
                store._reset_for_tests()
                self.payer_answer = answer
                job = self.go()
                self.assertEqual(self.gql.calls, [])
                self.assertEqual(job.last_error_code, f"invoice_{answer[1]}")

    def test_an_unverified_booking_gets_no_invoice(self):
        job = self.go(book=writes_mod.BookingResult(["p1"], False, ["discount"]))
        self.assertEqual(self.gql.calls, [])
        self.assertIn(invoice.UNVERIFIED, job.last_error_code)

    def test_an_unclear_persist_is_never_sent_again_and_the_deal_does_not_move(self):
        job = self.go(gql=FakeGql(persist=RuntimeError("timeout")))
        self.assertEqual((job.invoice_state, job.status), ("sending", store.NEEDS_REVIEW))
        self.assertIn(invoice.UNKNOWN, job.last_error_code)
        self.assertEqual(self.dw.moved, [])
        gql = FakeGql()
        res = invoice.send(job, gql=gql, public=None, writer=invoice.InvoiceWriter(gql), plan=plan(),
                           child_id="c1", today=TODAY)
        self.assertEqual((res.code, gql.calls), (invoice.UNKNOWN, []))
        self.assertFalse(store.mark_invoice_sending(job.id))

    def test_a_persist_without_a_clear_success_is_unknown_and_never_resent(self):
        bodies = ({"data": {"finance": {"invoices": {"create": {"invoices": [
                      {"__typename": "InvoiceError", "errors": [{"code": "x"}]}]}}}}},
                  {"data": {"finance": {"invoices": {"create": {"invoices": []}}}}},
                  {"data": {"finance": {"invoices": {"create": {"invoices": [
                      {"__typename": "InvoiceSuccess", "invoice": {"invoiceId": None, "total": "75.00"}}]}}}}})
        for body in bodies:
            with self.subTest():
                store._reset_for_tests()
                job = self.go(gql=FakeGql(persist=body))
                self.assertEqual((job.invoice_state, job.status, self.dw.moved), ("sending", store.NEEDS_REVIEW, []))
                self.assertIn(invoice.UNKNOWN, job.last_error_code)

    def test_a_saved_total_that_differs_is_a_problem_and_the_deal_stays(self):
        body = {"data": {"finance": {"invoices": {"create": {"invoices": [
            {"__typename": "InvoiceSuccess", "invoice": {"invoiceId": "inv-9", "total": "90.00"}}]}}}}}
        job = self.go(gql=FakeGql(persist=body))
        self.assertEqual((job.invoice_state, job.invoice_id, job.status), ("sent", "inv-9", store.NEEDS_REVIEW))
        self.assertIn(invoice.SENT_TOTAL_DIFFERS, job.last_error_code)
        self.assertEqual(self.dw.moved, [])

    def test_a_stage_move_that_raises_or_no_deal_writer_still_finishes_the_job(self):
        class Boom(FakeDealWriter):
            def set_invoice_sent(self, deal_id):
                raise RuntimeError("boom")
        job = self.go(deal_writer=Boom())
        self.assertEqual((job.invoice_state, job.status, job.last_error_code),
                         ("sent", store.NEEDS_REVIEW, "stage_write_failed"))
        self.assertIn("⚠️ Ad hoc done with problems", self.notifier.sent[-1]["text"])

    def test_a_sent_invoice_is_never_sent_again(self):
        job = self.go()
        gql = FakeGql()
        res = invoice.send(job, gql=gql, public=None, writer=invoice.InvoiceWriter(gql), plan=plan(),
                           child_id="c1", today=TODAY)
        self.assertEqual((res.code, gql.calls), (invoice.ALREADY, []))

    def test_nothing_to_pay_sends_nothing_and_is_not_a_problem(self):
        p = plan(discount=("1", "75.00"))
        job = self.go(p=p)
        self.assertEqual((self.gql.calls, job.status), ([], store.DONE))
        self.assertIn("invoice:invoice_nothing_to_pay", job.outcomes)

    def test_switch_off_means_no_invoice(self):
        with mock.patch.dict(os.environ, {"ADHOC_INVOICE": "off"}):
            job = self.go()
        self.assertEqual((self.gql.calls, job.status, job.invoice_state), ([], store.DONE, None))

    def test_a_failed_stage_move_is_a_problem_but_the_invoice_stands(self):
        job = self.go(deal_writer=FakeDealWriter(stage=deal_writeback.STAGE_WRITE_FAILED))
        self.assertEqual((job.invoice_state, job.status, job.last_error_code),
                         ("sent", store.NEEDS_REVIEW, "stage_write_failed"))


class ManualSendTests(InvoiceCase):
    """adhoc-invoice-send: a done job with no invoice (booked while ADHOC_INVOICE was off)."""

    def done_without_invoice(self):
        with mock.patch.dict(os.environ, {"ADHOC_INVOICE": "off"}):
            job = self.go()
        self.assertEqual((job.status, job.invoice_state), (store.DONE, None))
        return job

    def send(self, confirm, gql=None):
        self.gql2, self.dw2 = gql or FakeGql(), FakeDealWriter()
        return cli_invoice.run("1", confirm, gql=self.gql2, public=object(), writer=invoice.InvoiceWriter(self.gql2),
                               deal_writer=self.dw2, today=TODAY)

    def test_dry_run_previews_only_then_confirm_sends_once_and_moves_the_deal(self):
        self.done_without_invoice()
        dry = self.send(False)
        self.assertEqual((dry["result"], dry["period"], dry["preview"][0]["total"]), ("dry_run", "2027-01-03", "75.00"))
        self.assertEqual(self.gql2.modes(), ["Preview"])
        self.assertEqual(self.dw2.moved, [])
        sent = self.send(True)
        self.assertEqual((sent["result"], sent["invoiceId"], sent["stage"]), (invoice.SENT, "inv-1", "stage_invoice_sent"))
        self.assertEqual(self.gql2.modes(), ["Preview", "Persist"])
        job = store.latest_for_deal("1")
        self.assertEqual((job.invoice_state, job.invoice_id), ("sent", "inv-1"))
        self.assertIn("invoice:invoice_sent", job.outcomes)
        again = self.send(True)                                    # never a second invoice
        self.assertEqual(again["result"], "refused_invoice_already")
        self.assertEqual(self.gql2.calls, [])

    def test_a_mismatch_sends_nothing_and_the_deal_stays(self):
        self.done_without_invoice()
        out = self.send(True, gql=FakeGql(preview_total="86.00"))
        self.assertEqual(out["result"], invoice.MISMATCH)
        self.assertEqual((self.gql2.modes(), self.dw2.moved), (["Preview"], []))
        job = store.latest_for_deal("1")
        self.assertEqual((job.status, job.last_error_code), (store.NEEDS_REVIEW, invoice.MISMATCH))

    def test_confirm_needs_live_mode(self):
        self.done_without_invoice()
        with mock.patch.dict(os.environ, {"ADHOC_MODE": "dry"}):
            self.assertEqual(self.send(True)["result"], "refused_mode_not_live")
        self.assertEqual(self.gql2.calls, [])

    def test_refuses_a_job_that_is_not_done_or_missing(self):
        self.assertEqual(self.send(True)["result"], "no_job")
        self.go(book=writes_mod.BookingRejected("booking_rejected"))   # booking failed: not done
        self.assertEqual(self.send(True)["result"], "refused_job_not_done")
        self.assertEqual(self.gql2.calls, [])


class StageMoveTests(unittest.TestCase):
    def writer(self, stages, current):
        w = hs.HubSpotDealWriter.__new__(hs.HubSpotDealWriter)
        w.calls = []
        w.stage_names = lambda: stages
        w.get_deal = lambda deal_id: {"dealstage": current}
        w._call = lambda *a, **k: w.calls.append((a, k))
        return w

    STAGES = {"a1": ("Ad Hoc", "Approved"), "a2": ("Ad Hoc", "Invoice Sent"), "o1": ("Operations", "Invoice Sent")}

    def test_moves_only_from_approved_to_invoice_sent_once(self):
        w = self.writer(self.STAGES, "a1")
        w.move_adhoc_to_invoice_sent("9")
        self.assertEqual(w.calls, [(("PATCH", "/crm/v3/objects/deals/9"),
                                    {"json_body": {"properties": {"dealstage": "a2"}}, "attempts": 1})])

    def test_refuses_when_not_at_approved_or_stages_unclear(self):
        for stages, current in ((self.STAGES, "o1"), (self.STAGES, "a2"),
                                ({"a1": ("Ad Hoc", "Approved")}, "a1"),
                                (dict(self.STAGES, a3=("Ad Hoc", "Invoice sent ")), "a1")):
            with self.subTest(current=current):
                w = self.writer(stages, current)
                with self.assertRaises(ValueError):
                    w.move_adhoc_to_invoice_sent("9")
                self.assertEqual(w.calls, [])
