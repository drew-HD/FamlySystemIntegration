import tempfile
import unittest
from datetime import date
from pathlib import Path

from actions.xero_sync import invoices as iv
from actions.xero_sync import store
from core import xero

UUID = "11111111-2222-3333-4444-555555555555"
URNS = {"c1": "HD0001CW", "c2": "HD0002CW"}


def line(kind, amount, child="c1", frm=None, to=None, title="x"):
    out = {"type": kind, "amount": amount, "childId": child, "title": title}
    if frm:
        out.update({"from": frm, "to": to})
    return out


def inv(lines, no=101, amount=None, day="2026-12-01", status=1, bp="bp1", fid=None):
    total = amount if amount is not None else round(sum(ln["amount"] for ln in lines), 2)
    return {"id": fid or f"f{no}", "invoiceNo": no, "date": day, "due": "2026-12-15", "status": status,
            "billPayerId": bp, "amount": total, "lines": lines}


JAN = ("2027-01-01", "2027-01-31")


class GuardTests(unittest.TestCase):
    def journal(self, lines, status="POSTED", **extra):
        return {"ManualJournals": [dict({"Narration": "n", "Status": status, "LineAmountTypes": "NoTax",
                                         "JournalLines": lines}, **extra)]}

    def test_balanced_journal_on_fee_accounts_allowed(self):
        ok = self.journal([{"AccountCode": "7102", "LineAmount": 10.5}, {"AccountCode": "1000", "LineAmount": -10.5}])
        self.assertEqual(xero.check_write("PUT", "/api.xro/2.0/ManualJournals", ok), "ManualJournals")

    def test_journal_refusals(self):
        bad = [
            ("PUT", "/api.xro/2.0/ManualJournals",
             self.journal([{"AccountCode": "5000", "LineAmount": 1}, {"AccountCode": "1000", "LineAmount": -1}])),
            ("PUT", "/api.xro/2.0/ManualJournals",
             self.journal([{"AccountCode": "7100", "LineAmount": 1}, {"AccountCode": "1000", "LineAmount": -0.99}])),
            ("PUT", "/api.xro/2.0/ManualJournals", self.journal([{"AccountCode": "7100", "LineAmount": 0}])),
            ("PUT", "/api.xro/2.0/ManualJournals",
             self.journal([{"AccountCode": "7100", "LineAmount": "1"}, {"AccountCode": "1000", "LineAmount": -1}])),
            ("POST", "/api.xro/2.0/ManualJournals",
             self.journal([{"AccountCode": "7100", "LineAmount": 1}, {"AccountCode": "1000", "LineAmount": -1}])),
            ("POST", f"/api.xro/2.0/ManualJournals/{UUID}", {"ManualJournals": [{"Status": "POSTED"}]}),
            ("POST", f"/api.xro/2.0/ManualJournals/{UUID}",
             {"ManualJournals": [{"Status": "VOIDED", "Narration": "changed"}]}),
            ("PUT", f"/api.xro/2.0/ManualJournals/{UUID}", {"ManualJournals": [{"Status": "VOIDED"}]}),
            ("DELETE", f"/api.xro/2.0/ManualJournals/{UUID}", {}),
            ("PUT", "/api.xro/2.0/ManualJournals",
             self.journal([{"AccountCode": "7100", "LineAmount": 1}, {"AccountCode": "1000", "LineAmount": -1}],
                          status="DRAFT")),
            ("PUT", "/api.xro/2.0/ManualJournals",
             self.journal([{"AccountCode": "7100", "LineAmount": 1}, {"AccountCode": "1000", "LineAmount": -1}],
                          ManualJournalID=UUID)),
            ("PUT", "/api.xro/2.0/ManualJournals",
             self.journal([{"AccountCode": "7100", "LineAmount": 1}, {"AccountCode": "1000", "LineAmount": -1}],
                          LineAmountTypes="Exclusive")),
            ("PUT", "/api.xro/2.0/ManualJournals",
             self.journal([{"AccountCode": "7100", "LineAmount": 1, "TaxType": "OUTPUT2"},
                           {"AccountCode": "1000", "LineAmount": -1}])),
            ("PUT", "/api.xro/2.0/ManualJournals", {"manualjournals": [{"status": "POSTED", "journallines": [
                {"accountcode": "7511", "lineamount": 1}, {"accountcode": "1000", "lineamount": -1}]}]}),
        ]
        for method, path, body in bad:
            with self.subTest(method=method, path=path), self.assertRaises(xero.XeroWriteRefused):
                xero.check_write(method, path, body)

    def test_void_only_update_allowed(self):
        body = {"ManualJournals": [{"ManualJournalID": UUID, "Status": "VOIDED"}]}
        self.assertEqual(xero.check_write("POST", f"/api.xro/2.0/ManualJournals/{UUID}", body), "ManualJournals")

    def test_filter_values_are_checked(self):
        with self.assertRaises(xero.XeroError):
            xero._quote('Famly 1" || Status!="x')


class SplitTests(unittest.TestCase):
    def test_whole_and_partial_months_add_up_exactly(self):
        self.assertEqual(iv.split_by_days(300000, date(2027, 1, 1), date(2027, 3, 31)),
                         {"2027-01": 103333, "2027-02": 93333, "2027-03": 103334})
        parts = iv.split_by_days(100001, date(2027, 1, 15), date(2027, 4, 14))
        self.assertEqual(sorted(parts), ["2027-01", "2027-02", "2027-03", "2027-04"])
        self.assertEqual(sum(parts.values()), 100001)
        self.assertEqual(parts["2027-01"], 100001 * 17 // 90)

    def test_one_day_and_negative(self):
        self.assertEqual(iv.split_by_days(5000, date(2027, 1, 31), date(2027, 1, 31)), {"2027-01": 5000})
        parts = iv.split_by_days(-1000, date(2027, 1, 1), date(2027, 2, 28))
        self.assertEqual(sum(parts.values()), -1000)

    def test_backwards_range_held(self):
        with self.assertRaises(iv.Hold):
            iv.split_by_days(100, date(2027, 2, 1), date(2027, 1, 31))


class BuildTests(unittest.TestCase):
    def test_buckets_per_child(self):
        plan = iv.build(inv([line("PLAN", 1200.0, "c1", *JAN), line("PLAN", 800.0, "c2", *JAN),
                             line("PURCHASE", 45.5, "c1"), line("PURCHASE", 10.0, "c1"), line("DEPOSIT", 500.0, "c2")]),
                        URNS)
        self.assertEqual(plan.lines, {("HD0001CW", "7100"): 120000, ("HD0002CW", "7100"): 80000,
                                      ("HD0001CW", "1010"): 5550, ("HD0002CW", "7000"): 50000})
        self.assertEqual((plan.fee_month, plan.fee_7100, plan.advance), ("2027-01", 200000, {}))
        self.assertEqual(plan.total, 255550)

    def test_same_month_and_arrears_fees_go_to_1000(self):
        same = iv.build(inv([line("PLAN", 100.0, "c1", "2026-12-01", "2026-12-31")]), URNS)
        arrears = iv.build(inv([line("PLAN", 100.0, "c1", "2026-11-01", "2026-11-30")], day="2026-12-02"), URNS)
        self.assertEqual(list(same.lines), [("HD0001CW", "1000")])
        self.assertEqual(list(arrears.lines), [("HD0001CW", "1000")])
        self.assertIsNone(same.fee_month)

    def test_multi_month_or_custom_range_goes_to_7102(self):
        plan = iv.build(inv([line("PLAN", 3000.0, "c1", "2027-01-01", "2027-03-31")]), URNS)
        self.assertEqual(list(plan.lines), [("HD0001CW", "7102")])
        self.assertEqual(plan.advance, {"2027-01": 103333, "2027-02": 93333, "2027-03": 103334})
        two_lines = iv.build(inv([line("PLAN", 1000.0, "c1", *JAN), line("PLAN", 1000.0, "c1", "2027-02-01",
                                                                         "2027-02-28")]), URNS)
        self.assertEqual(two_lines.advance, {"2027-01": 100000, "2027-02": 100000})
        custom = iv.build(inv([line("PLAN", 900.0, "c1", "2027-01-15", "2027-02-14")]), URNS)
        self.assertEqual(list(custom.lines), [("HD0001CW", "7102")])
        self.assertEqual(sum(custom.advance.values()), 90000)

    def test_credit_paid_elsewhere_skipped_other_credit_held(self):
        for title in ("Ad hoc paid in Xero", "Paid through Bright Horizons", "paid via BRIGHT HORIZONS"):
            with self.subTest(title=title):
                plan = iv.build(inv([line("PURCHASE", 40.0), line("CREDIT", -40.0, None, title=title)]), URNS)
                self.assertEqual(plan.skip, "credit_line_paid_elsewhere")
        plan = iv.build(inv([line("PURCHASE", 40.0), line("CREDIT", -10.0, None, title="Goodwill")]), URNS)
        self.assertEqual(plan.lines, {("HD0001CW", "1010"): 3000})  # only ad hoc on it: applied to the ad hoc

    def test_statuses_and_cutover(self):
        self.assertTrue(iv.build(inv([], status=2, amount=0), URNS).cancelled)
        self.assertEqual(iv.build(inv([], status=3, amount=0), URNS).skip, "famly_credit_note")
        self.assertEqual(iv.build(inv([line("PURCHASE", 1.0)], day="2026-11-30"), URNS).skip, "before_cutover")
        with self.assertRaises(iv.Hold):
            iv.build(inv([line("PURCHASE", 1.0)], status=4), URNS)

    def test_holds_never_guess(self):
        cases = {
            "unknown_line_type": inv([line("DISCOUNT", -5.0)]),
            "child_urn_missing": inv([line("PURCHASE", 5.0, "c9")]),
            "fee_dates": inv([line("PLAN", 5.0, "c1", "2027-01-01", "bad")]),
            "amount": inv([line("PURCHASE", 5.001)], amount=5.0),
            "total_mismatch": inv([line("PURCHASE", 5.0)], amount=6.0),
            "negative_total": inv([line("PURCHASE", -5.0)]),
        }
        for note, invoice in cases.items():
            with self.subTest(note=note), self.assertRaises(iv.Hold) as ctx:
                iv.build(invoice, URNS)
            self.assertEqual(ctx.exception.note, note)
        with self.assertRaises(iv.Hold):
            iv.build(inv([line("PLAN", 5.0, "c1")]), URNS)  # fee line with no dates

    def test_xero_body_is_a_never_sent_sales_invoice(self):
        plan = iv.build(inv([line("PURCHASE", 45.5)]), URNS)
        body = plan.xero_invoice("contact-1")
        self.assertEqual((body["Type"], body["Status"], body["Reference"]), ("ACCREC", "AUTHORISED", "Famly 101"))
        self.assertNotIn("SentToContact", body)
        self.assertEqual(body["LineItems"][0]["UnitAmount"], 45.5)
        self.assertNotIn("c1", str(body))  # child ids never go to Xero, only URNs
        xero.check_write("PUT", "/api.xro/2.0/Invoices", {"Invoices": [body]})


class FakeXero:
    def __init__(self, invoices=(), journals=()):
        self.invoices, self.journals = list(invoices), list(journals)
        self.writes, self.fail_invoice, self.fail_after = [], None, None
        self.n = 0
        self.contact_status, self.fail_contact = "ACTIVE", None

    def get_contact(self, contact_id):
        return {"ContactID": contact_id, "ContactStatus": self.contact_status}

    def save_contact(self, body, contact_id=None):
        xero.check_write("POST", f"/api.xro/2.0/Contacts/{UUID}", {"Contacts": [body]})
        self.writes.append(("contact", body))
        if self.fail_contact:
            raise self.fail_contact
        self.contact_status = body["ContactStatus"]
        return self.get_contact(contact_id)

    def _id(self):
        self.n += 1
        return f"00000000-0000-0000-0000-{self.n:012d}"

    def create_invoice(self, body):
        xero.check_write("PUT", "/api.xro/2.0/Invoices", {"Invoices": [body]})
        self.writes.append(("invoice", body))
        if self.fail_invoice:
            raise self.fail_invoice
        saved = dict(body, InvoiceID=self._id(), InvoiceNumber=f"INV-{len(self.invoices) + 1}")
        self.invoices.append(saved)
        if self.fail_after:  # Xero created it, but the reply is lost
            raise self.fail_after
        return saved

    def void_invoice(self, invoice_id):
        xero.check_write("POST", f"/api.xro/2.0/Invoices/{UUID}",
                         {"Invoices": [{"InvoiceID": invoice_id, "Type": "ACCREC", "Status": "VOIDED"}]})
        self.writes.append(("void_invoice", invoice_id))
        return {"InvoiceID": invoice_id, "Status": "VOIDED"}

    def find_invoices(self, reference):
        return [i for i in self.invoices if i.get("Reference") == reference]

    def create_journal(self, body):
        xero.check_write("PUT", "/api.xro/2.0/ManualJournals", {"ManualJournals": [body]})
        self.writes.append(("journal", body))
        saved = dict(body, ManualJournalID=self._id())
        self.journals.append(saved)
        return saved

    def void_journal(self, journal_id):
        xero.check_write("POST", f"/api.xro/2.0/ManualJournals/{UUID}",
                         {"ManualJournals": [{"ManualJournalID": journal_id, "Status": "VOIDED"}]})
        self.writes.append(("void_journal", journal_id))
        return {"ManualJournalID": journal_id}

    def find_journals(self, narration):
        return [j for j in self.journals if j.get("Narration") == narration]


class SyncBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "s.sqlite3"
        self.posts = []
        code = store.allocate("bp1", "HDCW", "CW", self.path)
        store.mark_linked("bp1", "contact-1", self.path)
        self.assertEqual(code, "BP0001CW")

    def tearDown(self):
        self.dir.cleanup()

    def run_site(self, client, invoices, live=True, today=date(2026, 12, 10)):
        return iv.run_site("HDCW", invoices, URNS, client, live, self.posts.append, today=today,
                           store_path=self.path)

    def kinds(self, client):
        return [w[0] for w in client.writes]


class PushTests(SyncBase):
    def test_push_stores_and_reruns_write_nothing(self):
        client = FakeXero()
        run = self.run_site(client, [inv([line("PURCHASE", 45.5)])])
        self.assertEqual(run.rows[0].outcome, iv.PUSHED)
        self.assertEqual(client.writes[0][1]["Contact"], {"ContactID": "contact-1"})
        saved = store.get_invoice("f101", self.path)
        self.assertEqual((saved["status"], saved["total_cents"]), (store.INV_PUSHED, 4550))
        self.assertEqual((saved["bill_payer_id"], saved["xero_invoice_number"]), ("bp1", "INV-1"))  # for HubSpot
        run = self.run_site(client, [inv([line("PURCHASE", 45.5)])])
        self.assertEqual(run.rows[0].outcome, iv.ALREADY)
        self.assertEqual(len(client.writes), 1)

    def test_shared_bill_payer_uses_its_primarys_contact(self):
        store.set_shared("bp2", "bp1", "HDCW", self.path)
        client = FakeXero()
        self.run_site(client, [inv([line("PURCHASE", 5.0)], bp="bp2")])
        self.assertEqual(client.writes[0][1]["Contact"], {"ContactID": "contact-1"})

    def test_no_contact_held_and_posted_once(self):
        client = FakeXero()
        for _ in range(2):
            run = self.run_site(client, [inv([line("PURCHASE", 5.0)], bp="nobody")])
        self.assertEqual((run.rows[0].outcome, run.rows[0].note), (iv.HELD, "no_xero_contact"))
        self.assertEqual(client.writes, [])
        self.assertEqual(len(self.posts), 1)
        self.assertIn("Famly invoice 101", self.posts[0])

    def test_lost_reply_never_duplicates(self):
        client = FakeXero()
        client.fail_after = xero.XeroError("timeout")
        with self.assertRaises(xero.XeroError):
            self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        self.assertEqual(store.get_invoice("f101", self.path)["status"], store.INV_PENDING)
        client.fail_after = None
        run = self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        self.assertEqual(run.rows[0].outcome, iv.PUSHED)
        self.assertEqual(self.kinds(client), ["invoice"])  # adopted, not created again
        self.assertEqual(len(client.invoices), 1)

    def test_two_xero_invoices_with_the_reference_held(self):
        client = FakeXero(invoices=[{"InvoiceID": "a", "Reference": "Famly 101"},
                                    {"InvoiceID": "b", "Reference": "Famly 101"}])
        store.set_invoice("f101", "HDCW", store.INV_PENDING, self.path, invoice_no="101")
        run = self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        self.assertEqual(run.rows[0].note, "duplicate_in_xero")
        self.assertEqual(client.writes, [])

    def test_xero_400_held_then_retried(self):
        client = FakeXero()
        client.fail_invoice = xero.XeroError("bad", 400, ["Account code 1010 is archived"])
        run = self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        self.assertEqual(run.rows[0].note, "xero_rejected")
        self.assertEqual(run.rejections[0][1], ["Account code 1010 is archived"])
        client.fail_invoice = None
        self.assertEqual(self.run_site(client, [inv([line("PURCHASE", 5.0)])]).rows[0].outcome, iv.PUSHED)

    def test_changed_after_push_flagged_once_not_rewritten(self):
        client = FakeXero()
        self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        for _ in range(2):
            run = self.run_site(client, [inv([line("PURCHASE", 7.0)])])
        self.assertEqual(run.rows[0].note, "changed_after_push")
        self.assertEqual(self.kinds(client), ["invoice"])
        self.assertEqual(len(self.posts), 1)

    def test_dry_run_writes_nothing(self):
        client = FakeXero()
        run = self.run_site(client, [inv([line("PLAN", 3000.0, "c1", "2027-01-01", "2027-03-31")])], live=False)
        self.assertEqual(run.rows[0].outcome, iv.WOULD_PUSH)
        self.assertEqual(client.writes, [])
        self.assertIsNone(store.get_invoice("f101", self.path))
        self.assertEqual(len(run.journal_rows), 3)

    def test_skips(self):
        client = FakeXero()
        run = self.run_site(client, [inv([line("PURCHASE", 4.0), line("CREDIT", -4.0, None, title="Paid in Xero")]),
                                     inv([line("PURCHASE", 4.0)], no=102, day="2026-11-01")])
        self.assertEqual([r.note for r in run.rows], ["before_cutover", "credit_line_paid_elsewhere"])
        self.assertEqual(client.writes, [])


class AdvanceJournalTests(SyncBase):
    def test_7102_invoice_gets_one_journal_per_month(self):
        client = FakeXero()
        self.run_site(client, [inv([line("PLAN", 3000.0, "c1", "2027-01-01", "2027-03-31")])])
        journals = [w[1] for w in client.writes if w[0] == "journal"]
        self.assertEqual([j["Date"] for j in journals], ["2027-01-01", "2027-02-01", "2027-03-01"])
        self.assertEqual([j["JournalLines"][0]["LineAmount"] for j in journals], [1033.33, 933.33, 1033.34])
        self.assertTrue(all(j["JournalLines"][0]["AccountCode"] == "7102" and j["JournalLines"][1]["AccountCode"]
                            == "1000" for j in journals))
        self.assertEqual(self.kinds(client), ["invoice", "journal", "journal", "journal"])
        self.run_site(client, [inv([line("PLAN", 3000.0, "c1", "2027-01-01", "2027-03-31")])])
        self.assertEqual(len(client.writes), 4)  # rerun: nothing new

    def test_journal_lost_reply_adopted_on_rerun(self):
        client = FakeXero()
        store.set_journal("7102:f101:2027-01", "HDCW", "7102", "2027-01", 103333, store.J_PENDING, self.path, "f101")
        client.journals.append({"Narration": "Famly 101 advance fees 2027-01", "ManualJournalID": "j-old"})
        self.run_site(client, [inv([line("PLAN", 3000.0, "c1", "2027-01-01", "2027-03-31")])])
        self.assertEqual(self.kinds(client), ["invoice", "journal", "journal"])  # Jan adopted
        self.assertEqual(store.get_journal("7102:f101:2027-01", self.path)["xero_journal_id"], "j-old")

    def test_void_voids_future_journals_and_flags_reached_ones(self):
        client = FakeXero()
        self.run_site(client, [inv([line("PLAN", 3000.0, "c1", "2026-12-01", "2027-02-28")])])
        run = self.run_site(client, [inv([], status=2, amount=0)], today=date(2027, 1, 5))
        self.assertEqual(run.rows[0].outcome, iv.VOIDED)
        voided = [w for w in client.writes if w[0] == "void_journal"]
        self.assertEqual(len(voided), 1)  # Feb only; Dec and Jan already reached
        self.assertEqual(store.get_invoice("f101", self.path)["status"], store.INV_VOIDED)
        self.assertIn("2026-12, 2027-01", self.posts[-1])


class ReviewFixTests(SyncBase):
    PLAN3 = staticmethod(lambda: inv([line("PLAN", 3000.0, "c1", "2027-01-01", "2027-03-31")]))

    def test_dry_run_never_finishes_missing_journals(self):
        client = FakeXero()
        self.run_site(client, [self.PLAN3()])
        store.set_journal("7102:f101:2027-03", "HDCW", "7102", "2027-03", 103334, store.J_HELD, self.path, "f101")
        n = len(client.writes)
        self.run_site(client, [self.PLAN3()], live=False)
        self.assertEqual(len(client.writes), n)

    def test_duplicate_hold_keeps_pending_and_never_creates(self):
        client = FakeXero(invoices=[{"InvoiceID": "a", "Reference": "Famly 101"},
                                    {"InvoiceID": "b", "Reference": "Famly 101"}])
        store.set_invoice("f101", "HDCW", store.INV_PENDING, self.path, invoice_no="101")
        for _ in range(2):
            run = self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        self.assertEqual(run.rows[0].note, "duplicate_in_xero")
        self.assertEqual(client.writes, [])
        self.assertEqual(store.get_invoice("f101", self.path)["status"], store.INV_PENDING)
        self.assertEqual(len(self.posts), 1)

    def test_pending_row_held_by_bad_data_is_still_looked_up(self):
        client = FakeXero()
        client.fail_after = xero.XeroError("timeout")
        with self.assertRaises(xero.XeroError):
            self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        client.fail_after = None
        self.run_site(client, [inv([line("PURCHASE", 5.0)], amount=9.0)])  # total mismatch now: held
        self.assertEqual(store.get_invoice("f101", self.path)["status"], store.INV_PENDING)
        self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        self.assertEqual(len(client.invoices), 1)
        run = self.run_site(client, [inv([], status=2, amount=0)])
        self.assertEqual(run.rows[0].outcome, iv.VOIDED)  # still found and voided

    def test_void_rejected_stays_pushed_and_its_7100_still_released(self):
        class Paid(FakeXero):
            def void_invoice(self, invoice_id):
                raise xero.XeroError("paid", 400, ["Invoice has payments"])
        client = Paid()
        self.run_site(client, [inv([line("PLAN", 1000.0, "c1", *JAN)])])
        self.run_site(client, [inv([], status=2, amount=0)])
        self.assertEqual(store.get_invoice("f101", self.path)["status"], store.INV_PUSHED)
        self.run_site(client, [inv([], status=2, amount=0)], today=date(2027, 1, 1))
        journals = [w[1] for w in client.writes if w[0] == "journal"]
        self.assertEqual(journals[0]["JournalLines"][0]["LineAmount"], 1000.0)
        self.assertEqual(sum("refused" in p or "void" in p for p in self.posts), 1)

    def test_rejected_7100_release_retried_once_posted(self):
        class Flaky(FakeXero):
            fail = True
            def create_journal(self, body):
                if self.fail:
                    raise xero.XeroError("bad", 400, ["Account 7100 locked"])
                return super().create_journal(body)
        client = Flaky()
        self.run_site(client, [inv([line("PLAN", 1000.0, "c1", *JAN)])], today=date(2027, 1, 1))
        self.assertEqual([w[0] for w in client.writes], ["invoice"])
        client.fail = False
        self.run_site(client, [inv([line("PLAN", 1000.0, "c1", *JAN)])], today=date(2027, 1, 2))
        self.run_site(client, [inv([line("PLAN", 1000.0, "c1", *JAN)])], today=date(2027, 1, 3))
        journals = [w[1] for w in client.writes if w[0] == "journal"]
        self.assertEqual(len(journals), 1)
        self.assertIn("release 1", journals[0]["Narration"])
        self.assertEqual(sum("7100 release" in p for p in self.posts), 1)

    def test_additions_after_a_drop_are_still_released(self):
        client = FakeXero()
        jan = lambda no, amt, status=1: inv([line("PLAN", amt, "c1", *JAN)] if status == 1 else [], no=no,
                                            status=status, amount=amt if status == 1 else 0)
        self.run_site(client, [jan(101, 1000.0), jan(102, 500.0)], today=date(2027, 1, 1))
        self.run_site(client, [jan(101, 0, 2), jan(102, 500.0)], today=date(2027, 1, 2))  # drop flagged
        self.run_site(client, [jan(101, 0, 2), jan(102, 500.0), jan(103, 200.0)], today=date(2027, 1, 3))
        journals = [w[1] for w in client.writes if w[0] == "journal"]
        self.assertEqual([j["JournalLines"][0]["LineAmount"] for j in journals], [1500.0, 200.0])

    def test_two_equal_drops_both_flagged_and_later_additions_released(self):
        client = FakeXero()
        jan = lambda no, amt, status=1: inv([line("PLAN", amt, "c1", *JAN)] if status == 1 else [], no=no,
                                            status=status, amount=amt if status == 1 else 0)
        self.run_site(client, [jan(101, 500.0), jan(102, 500.0), jan(103, 100.0)], today=date(2027, 1, 1))
        self.run_site(client, [jan(101, 0, 2), jan(102, 500.0), jan(103, 100.0)], today=date(2027, 1, 2))
        self.run_site(client, [jan(101, 0, 2), jan(102, 0, 2), jan(103, 100.0)], today=date(2027, 1, 3))
        self.assertEqual(sum("exceed" in p for p in self.posts), 2)
        self.run_site(client, [jan(101, 0, 2), jan(102, 0, 2), jan(103, 100.0), jan(104, 50.0)],
                      today=date(2027, 1, 4))
        journals = [w[1] for w in client.writes if w[0] == "journal"]
        self.assertEqual([j["JournalLines"][0]["LineAmount"] for j in journals], [1100.0, 50.0])

    def test_cancel_finds_and_voids_a_pending_future_journal(self):
        client = FakeXero()
        self.run_site(client, [self.PLAN3()])
        store.set_journal("7102:f101:2027-03", "HDCW", "7102", "2027-03", 103334, store.J_PENDING, self.path,
                          "f101")
        self.run_site(client, [inv([], status=2, amount=0)])
        self.assertEqual(len([w for w in client.writes if w[0] == "void_journal"]), 3)

    def test_rejected_7102_journal_posted_to_slack_once(self):
        class NoJournals(FakeXero):
            def create_journal(self, body):
                raise xero.XeroError("bad", 400, ["Account 7102 archived"])
        client = NoJournals()
        for _ in range(3):
            self.run_site(client, [self.PLAN3()])
        self.assertEqual(sum("advance-fee journals" in p for p in self.posts), 1)
        self.assertEqual([w[0] for w in client.writes], ["invoice"])


class CancelTests(SyncBase):
    def test_cancelled_before_push_skipped(self):
        client = FakeXero()
        run = self.run_site(client, [inv([], status=2, amount=0)])
        self.assertEqual(run.rows[0].note, "cancelled_not_pushed")
        self.assertEqual(client.writes, [])

    def test_held_then_cancelled_becomes_skipped_and_forgets_its_decision(self):  # City 497
        store.set_invoice("f101", "HDCW", store.INV_HELD, self.path, invoice_no="101", note="adjustment_decision")
        nonce = store.ask_decision("f101", "HDCW", "101", "fp", self.path)
        store.decide("f101", nonce, iv.D_LEAVE_OUT, "drew", self.path)
        self.run_site(FakeXero(), [inv([], status=2, amount=0)], live=False)  # a dry run changes nothing
        self.assertEqual(store.get_invoice("f101", self.path)["status"], store.INV_HELD)
        client = FakeXero()
        self.run_site(client, [inv([], status=2, amount=0)])
        self.assertEqual(store.get_invoice("f101", self.path)["status"], store.INV_SKIPPED)
        self.assertIsNone(store.decision_for("f101", "fp", self.path))
        self.assertEqual(client.writes, [])
        self.assertEqual(self.posts, [])

    def test_cancelled_after_push_voided_once(self):
        client = FakeXero()
        self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        self.assertEqual(self.run_site(client, [inv([], status=2, amount=0)], live=False).rows[0].outcome,
                         iv.WOULD_VOID)
        for _ in range(2):
            run = self.run_site(client, [inv([], status=2, amount=0)])
        self.assertEqual(self.kinds(client), ["invoice", "void_invoice"])
        self.assertEqual(run.rows[0].note, "voided")

    def test_void_refused_by_xero_held(self):
        class Paid(FakeXero):
            def void_invoice(self, invoice_id):
                raise xero.XeroError("paid", 400, ["Invoice has payments"])
        client = Paid()
        self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        run = self.run_site(client, [inv([], status=2, amount=0)])
        self.assertEqual(run.rows[0].note, "void_rejected")


class Release7100Tests(SyncBase):
    def jan(self, no, amount):
        return inv([line("PLAN", amount, "c1", *JAN)], no=no)

    def test_released_on_or_after_the_1st_once_with_top_ups(self):
        client = FakeXero()
        self.run_site(client, [self.jan(101, 1000.0), self.jan(102, 500.0)], today=date(2026, 12, 20))
        self.assertEqual(self.kinds(client), ["invoice", "invoice"])  # not yet the 1st
        self.run_site(client, [self.jan(101, 1000.0), self.jan(102, 500.0)], today=date(2027, 1, 1))
        journals = [w[1] for w in client.writes if w[0] == "journal"]
        self.assertEqual(len(journals), 1)
        self.assertEqual((journals[0]["Date"], journals[0]["JournalLines"][0]),
                         ("2027-01-01", {"AccountCode": "7100", "LineAmount": 1500.0}))
        self.run_site(client, [self.jan(101, 1000.0), self.jan(102, 500.0)], today=date(2027, 1, 2))
        self.assertEqual(len([w for w in client.writes if w[0] == "journal"]), 1)  # rerun: nothing
        self.run_site(client, [self.jan(101, 1000.0), self.jan(102, 500.0), self.jan(103, 250.0)],
                      today=date(2027, 1, 3))
        journals = [w[1] for w in client.writes if w[0] == "journal"]
        self.assertEqual(journals[-1]["JournalLines"][0]["LineAmount"], 250.0)
        self.assertIn("release 2", journals[-1]["Narration"])

    def test_void_after_release_flagged_not_reversed(self):
        client = FakeXero()
        self.run_site(client, [self.jan(101, 1000.0)], today=date(2027, 1, 1))
        self.run_site(client, [inv([], no=101, status=2, amount=0)], today=date(2027, 1, 5))
        self.assertEqual([w[0] for w in client.writes], ["invoice", "journal", "void_invoice"])
        self.assertTrue(any("7100" in p and "10.00" not in p for p in self.posts))
        self.assertTrue(any("exceed" in p for p in self.posts))
        n = len(self.posts)
        self.run_site(client, [inv([], no=101, status=2, amount=0)], today=date(2027, 1, 6))
        self.assertEqual(len(self.posts), n)  # flagged once

    def test_dry_run_previews_the_release(self):
        run = self.run_site(FakeXero(), [self.jan(101, 1000.0)], live=False, today=date(2027, 1, 1))
        self.assertIn("would journal 7100->1000 2027-01 1000.00", run.journal_rows)


if __name__ == "__main__":
    unittest.main()


DEC = ("2026-12-01", "2026-12-31")


class AdjustmentTests(unittest.TestCase):
    """CUSTOM / CREDIT lines (Drew 2026-12-10), modelled on the 14 invoices held in the first prod dry run."""

    def test_only_fees_takes_it_off_the_fees_pro_rata(self):
        plan = iv.build(inv([line("PLAN", 100.0, "c1", *JAN), line("PLAN", 300.0, "c2", *JAN),
                             line("CUSTOM", -10.01, None, title="Sibling discount")]), URNS)
        self.assertEqual(plan.lines, {("HD0001CW", "7100"): 9750, ("HD0002CW", "7100"): 29249})
        self.assertEqual((plan.fee_month, plan.fee_7100, plan.total), ("2027-01", 38999, 38999))

    def test_annualised_advance_spread_evenly_over_months(self):  # CW 634
        months = [("2026-12-01", "2026-12-31"), ("2027-01-01", "2027-01-31"), ("2027-02-01", "2027-02-28")]
        lines = [line("PLAN", a, "c1", *m) for a, m in zip((2429.28, 2194.0, 2082.24), months)]
        plan = iv.build(inv(lines + [line("CUSTOM", -705.52, "c1", title="Adjustment for Annualisation")]), URNS)
        self.assertEqual(plan.lines, {("HD0001CW", "7102"): 600000})
        self.assertEqual(plan.advance, {"2026-12": 200000, "2027-01": 200000, "2027-02": 200000})
        odd = iv.build(inv(lines + [line("CUSTOM", -705.53, "c1", title="Adjustment for Annualisation")]), URNS)
        self.assertEqual(odd.advance, {"2026-12": 199999, "2027-01": 199999, "2027-02": 200001})
        self.assertEqual(sum(odd.advance.values()), odd.total)
        plain = iv.build(inv(lines), URNS)  # no adjustment: by days, as before
        self.assertEqual(plain.advance, {"2026-12": 242928, "2027-01": 219400, "2027-02": 208224})

    def test_ad_hoc_or_bh_title_goes_to_the_ad_hoc(self):
        for title in ("Discount on ad hoc", "BH top-up", "Ad-hoc correction"):
            with self.subTest(title=title):
                plan = iv.build(inv([line("PLAN", 100.0, "c1", *JAN), line("PURCHASE", 50.0),
                                     line("CUSTOM", -20.0, None, title=title)]), URNS)
                self.assertEqual(plan.lines, {("HD0001CW", "7100"): 10000, ("HD0001CW", "1010"): 3000})

    def test_amount_equal_to_ad_hoc_or_fees_goes_there(self):
        adhoc = iv.build(inv([line("PLAN", 100.0, "c1", *JAN), line("PURCHASE", 75.0),
                              line("CUSTOM", -75.0, None, title="Correction")]), URNS)
        self.assertEqual(adhoc.lines, {("HD0001CW", "7100"): 10000, ("HD0001CW", "1010"): 0})
        fees = iv.build(inv([line("PLAN", 8.0, "c1", "2026-12-07", "2026-12-07"), line("PURCHASE", 75.0),
                             line("CUSTOM", -8.0, "c1", title="cancelling out the extras")]), URNS)  # City 685
        self.assertEqual(fees.lines, {("HD0001CW", "1000"): 0, ("HD0001CW", "1010"): 7500})
        self.assertEqual(fees.total, 7500)

    def test_otherwise_split_pro_rata_rounding_on_ad_hoc(self):
        plan = iv.build(inv([line("PLAN", 100.0, "c1", *JAN), line("PURCHASE", 50.0),
                             line("CUSTOM", -10.0, None, title="Goodwill")]), URNS)
        self.assertEqual(plan.lines, {("HD0001CW", "7100"): 9334, ("HD0001CW", "1010"): 4666})
        self.assertEqual(plan.fee_7100, 9334)

    def test_cut_off_or_paid_titles_are_asked(self):  # City 680/497/662, West 717/690/720, CW 656
        for title in ("Referral reward (see famly new…", "Otto's Dec fees already paid", "Payment November 5",
                      "already paid", "Credit for wrong funding calcu..."):
            with self.subTest(title=title), self.assertRaises(iv.Hold) as ctx:
                iv.build(inv([line("PLAN", 100.0, "c1", *JAN), line("CUSTOM", -5.0, None, title=title)]), URNS)
            self.assertEqual(ctx.exception.note, "adjustment_decision")

    def test_decisions(self):
        lines = [line("PLAN", 1170.0, "c1", *JAN), line("PURCHASE", 150.0),
                 line("CREDIT", -300.0, None, title="Ad Hoc already paid externally…")]  # City 497
        out = iv.build(inv(lines), URNS, iv.D_LEAVE_OUT)
        self.assertEqual(out.lines, {("HD0001CW", "7100"): 117000})
        self.assertEqual((out.total, out.fee_7100), (117000, 117000))
        self.assertEqual(iv.build(inv(lines), URNS, iv.D_SKIP).skip, "decided_skip")
        fees = iv.build(inv(lines), URNS, iv.D_PLAN)
        self.assertEqual(fees.lines, {("HD0001CW", "7100"): 87000, ("HD0001CW", "1010"): 15000})
        with self.assertRaises(iv.Hold) as ctx:  # 150 - 300 < 0
            iv.build(inv(lines), URNS, iv.D_ADHOC)
        self.assertEqual(ctx.exception.note, "negative_line")
        split = iv.build(inv(lines), URNS, iv.D_SPLIT)
        self.assertEqual(split.lines, {("HD0001CW", "7100"): 90410, ("HD0001CW", "1010"): 11590})
        with self.assertRaises(iv.Hold) as ctx:
            iv.build(inv([line("PLAN", 10.0, "c1", *JAN), line("CUSTOM", -1.0, None, title="paid")]), URNS, iv.D_ADHOC)
        self.assertEqual(ctx.exception.note, "decision_impossible")

    def test_skips_note_bh_and_zero(self):
        note = inv([line("PLAN", 1437.0, "c1", "2027-02-01", "2027-02-28")])  # City 636
        note["note"] = "Clearing nursery month paid in advance through Xero."
        self.assertEqual(iv.build(note, URNS).skip, "paid_in_advance_in_xero")
        bh = inv([line("PURCHASE", 480.0), line("CUSTOM", -480.0, "c1", title="Bright Horizons Back-up Care 1…")])
        self.assertEqual(iv.build(bh, URNS).skip, "credit_line_paid_elsewhere")  # City 736
        zero = inv([line("PURCHASE", 90.0), line("CUSTOM", -90.0, None, title="already paid")])  # West 690
        self.assertEqual(iv.build(zero, URNS, iv.D_ADHOC).skip, "zero_total")

    def test_negative_total_still_held(self):  # City 680: a credit on account needs a credit note (later)
        with self.assertRaises(iv.Hold) as ctx:
            iv.build(inv([line("PLAN", 128.29, "c1", *JAN), line("CREDIT", -150.0, None, title="Referral…")]),
                     URNS, iv.D_PLAN)
        self.assertEqual(ctx.exception.note, "negative_line")
        with self.assertRaises(iv.Hold) as ctx:
            iv.build(inv([line("PURCHASE", 5.0), line("CUSTOM", -2.0, None, title="x")], amount=4.0), URNS)
        self.assertEqual(ctx.exception.note, "total_mismatch")


class DecisionFlowTests(SyncBase):
    def setUp(self):
        super().setUp()
        self.asked = []

    def run_ask(self, client, invoices, live=True):
        return iv.run_site("HDCW", invoices, URNS, client, live, self.posts.append, today=date(2026, 12, 10),
                           store_path=self.path, ask=lambda text, value: self.asked.append((text, value)) or "ts")

    def click(self, action, value):
        from actions.xero_sync import decision
        from unittest import mock
        with mock.patch.object(store, "store_path", return_value=self.path):
            return decision.handle_click(action, value, "U1")

    LINES = [line("PLAN", 1170.0, "c1", *JAN), line("PURCHASE", 150.0),
             line("CREDIT", -300.0, None, title="Ad Hoc already paid externally…")]

    def test_ask_once_click_once_then_applied(self):
        from integrations import slack
        client = FakeXero()
        for _ in range(2):
            run = self.run_ask(client, [inv(self.LINES)])
        self.assertEqual((run.rows[0].outcome, run.rows[0].note), (iv.HELD, "adjustment_decision"))
        self.assertEqual(len(self.asked), 1)
        text, value = self.asked[0]
        self.assertIn("Famly invoice 101", text)
        self.assertIn("Ad Hoc already paid externally", text)
        self.assertTrue(value.startswith("f101:"))
        self.assertEqual(client.writes, [])
        self.assertIn("Recorded", self.click(slack.ACTION_XERO_LEAVE_OUT, value))
        self.assertIn("already been answered", self.click(slack.ACTION_XERO_SKIP, value))
        self.assertIn("out of date", self.click(slack.ACTION_XERO_SKIP, "f101:wrong"))
        self.assertIn("Unknown", self.click(slack.ACTION_XERO_SKIP, "f999:x"))
        run = self.run_ask(client, [inv(self.LINES)])
        self.assertEqual(run.rows[0].outcome, iv.PUSHED)
        self.assertEqual(client.writes[0][1]["LineItems"][0]["UnitAmount"], 1170.0)
        self.assertEqual(client.writes[0][1]["LineItems"][0]["AccountCode"], "7100")

    def test_changed_invoice_asked_again_old_decision_ignored(self):
        from integrations import slack
        client = FakeXero()
        self.run_ask(client, [inv(self.LINES)])
        self.click(slack.ACTION_XERO_SKIP, self.asked[0][1])
        changed = self.LINES[:2] + [line("CREDIT", -150.0, None, title="Ad Hoc already paid externally…")]
        run = self.run_ask(client, [inv(changed)])
        self.assertEqual(run.rows[0].note, "adjustment_decision")
        self.assertEqual(len(self.asked), 2)
        self.assertIn("out of date", self.click(slack.ACTION_XERO_FEES, self.asked[0][1]))

    def test_impossible_decision_asked_again(self):
        from integrations import slack
        client = FakeXero()
        lines = [line("PLAN", 100.0, "c1", *JAN), line("CUSTOM", -5.0, None, title="paid")]
        self.run_ask(client, [inv(lines)])
        self.click(slack.ACTION_XERO_ADHOC, self.asked[0][1])
        run = self.run_ask(client, [inv(lines)])
        self.assertEqual(run.rows[0].note, "decision_impossible")
        self.assertEqual(len(self.asked), 2)
        self.assertIn("does not fit", self.asked[1][0])
        self.click(slack.ACTION_XERO_FEES, self.asked[1][1])
        self.assertEqual(self.run_ask(client, [inv(lines)]).rows[0].outcome, iv.PUSHED)

    def test_dry_run_never_asks_or_stores(self):
        self.run_ask(FakeXero(), [inv(self.LINES)], live=False)
        self.assertEqual(self.asked, [])
        self.assertIsNone(store.decision_for("f101", iv.fingerprint(inv(self.LINES)), self.path))

    def test_failed_post_asked_again(self):
        client = FakeXero()
        iv.run_site("HDCW", [inv(self.LINES)], URNS, client, True, self.posts.append, today=date(2026, 12, 10),
                    store_path=self.path, ask=lambda text, value: None)
        self.run_ask(client, [inv(self.LINES)])
        self.assertEqual(len(self.asked), 1)

    def test_decision_ending_negative_asked_again(self):
        from integrations import slack
        client = FakeXero()
        self.run_ask(client, [inv(self.LINES)])
        self.click(slack.ACTION_XERO_ADHOC, self.asked[0][1])  # 150 - 300 < 0
        run = self.run_ask(client, [inv(self.LINES)])
        self.assertEqual(run.rows[0].note, "negative_line")
        self.assertEqual(len(self.asked), 2)

    def test_bad_click_values(self):
        from integrations import slack
        for value in ("", None, "nocolon"):
            with self.subTest(value=value):
                self.assertIn("Unknown", self.click(slack.ACTION_XERO_FEES, value))

    def test_pushed_invoice_later_skipped_is_flagged_not_silent(self):
        client = FakeXero()
        self.run_ask(client, [inv([line("PURCHASE", 5.0)])])
        changed = inv([line("PURCHASE", 5.0), line("CUSTOM", -5.0, None, title="Bright Horizons")])
        run = self.run_ask(client, [changed])
        self.assertEqual(run.rows[0].note, "changed_after_push")
        self.assertTrue(any("changed in Famly" in p for p in self.posts))


class LineTextTests(unittest.TestCase):
    """Drew 2026-12-11: nursery fee lines show the month(s) they cover; other lines keep their label."""

    def text(self, lines, **kw):
        plan = iv.build(inv(lines, **kw), URNS)
        return sorted(ln["Description"] for ln in plan.xero_invoice("contact-1")["LineItems"])

    def test_this_month_next_month_and_advance(self):
        self.assertEqual(self.text([line("PLAN", 100.0, "c1", "2026-12-01", "2026-12-31")]),
                         ["Nursery Fees (Dec) HD0001CW"])
        self.assertEqual(self.text([line("PLAN", 100.0, "c1", "2027-01-01", "2027-01-31")]),
                         ["Nursery Fees (Jan) HD0001CW"])                         # next month (7100)
        self.assertEqual(self.text([line("PLAN", 100.0, "c1", "2027-01-01", "2027-01-31"),
                                    line("PLAN", 100.0, "c1", "2027-02-01", "2027-02-28"),
                                    line("PLAN", 100.0, "c1", "2027-03-01", "2027-03-31")]),
                         ["Nursery Fees (Jan–Mar) HD0001CW"])               # paid in advance (7102)
        self.assertEqual(self.text([line("PLAN", 100.0, "c1", "2026-12-01", "2026-12-31"),
                                    line("PLAN", 100.0, "c1", "2027-01-01", "2027-01-31"),
                                    line("PLAN", 100.0, "c1", "2027-02-01", "2027-02-28")]),
                         ["Nursery Fees (Dec–Feb) HD0001CW"])               # across the year end

    def test_ad_hoc_and_deposit_lines_unchanged(self):
        texts = self.text([line("PLAN", 100.0, "c1", "2026-12-01", "2026-12-31"), line("PURCHASE", 20.0, "c2")])
        self.assertEqual(texts, ["Ad hoc sessions HD0002CW", "Nursery Fees (Dec) HD0001CW"])


class XeroSlackTargetTests(unittest.TestCase):
    def test_xero_messages_go_to_the_user_when_set_else_the_channel(self):
        from unittest import mock
        from integrations import slack
        sent = []
        reply = mock.Mock(status_code=200, json=lambda: {"ok": True, "channel": "D1", "ts": "1"})
        env = {"SLACK_BOT_TOKEN": "t", "SLACK_CHANNEL_ID": "C-chan"}
        with mock.patch.object(slack.requests, "post", side_effect=lambda *a, **k: sent.append(k["json"]) or reply):
            with mock.patch.dict("os.environ", dict(env, XERO_SLACK_USER="U-drew"), clear=False):
                slack.post_xero_notice("hi")
                slack.post_xero_decision("which?", "v")
            with mock.patch.dict("os.environ", env, clear=False):
                import os
                os.environ.pop("XERO_SLACK_USER", None)
                slack.post_xero_notice("hi")
                slack.post_notice("plain")
        self.assertEqual([p["channel"] for p in sent], ["U-drew", "U-drew", "C-chan", "C-chan"])
