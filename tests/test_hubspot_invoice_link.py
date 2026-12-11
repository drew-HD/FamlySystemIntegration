"""hubspot-invoice-link (Drew 2026-12-11): HubSpot invoices from our Xero push -> bill payer -> BP code -> the ONE
contact with that code -> link to it and to the payer's operations deals where it holds the Bill Payer label;
adds only missing links; ambiguous cases listed; dry sends nothing; writer guard; store columns."""

import csv
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions.hubspot_bp_code import runner as bp
from actions.hubspot_invoice_link import runner
from core.hubspot import HubSpotDealWriter, HubSpotError

BP = 7

PUSHED = [
    {"famly_invoice_id": "f1", "site": "HDCW", "xero_invoice_id": "x1", "xero_invoice_number": "INV-1",
     "bill_payer_id": "p1", "total_cents": 12000},
    {"famly_invoice_id": "f2", "site": "HDCW", "xero_invoice_id": "x2", "xero_invoice_number": "INV-2",
     "bill_payer_id": "p1"},
    {"famly_invoice_id": "f3", "site": "HDCL", "xero_invoice_id": "x3", "xero_invoice_number": "INV-2",
     "bill_payer_id": "p2"},                                                   # same number, other company
    {"famly_invoice_id": "f4", "site": "HDCW", "xero_invoice_id": "x4", "xero_invoice_number": "INV-4",
     "bill_payer_id": None},
    {"famly_invoice_id": "f5", "site": "HDCW", "xero_invoice_id": "x5", "xero_invoice_number": "INV-5",
     "bill_payer_id": "p5"},
    {"famly_invoice_id": "f6", "site": "HDCW", "xero_invoice_id": "x6", "xero_invoice_number": "INV-6",
     "bill_payer_id": "p6"},
]
CODES = {"p1": ("HDCW", "BP0001CW"), "p2": ("HDCL", "BP0001CL"), "p6": ("HDCW", "BP0006CW")}
CHILDREN = {"p1": ["k1", "k2"]}
REGISTRY = {"k1": ["d1"], "k2": ["d2"]}


class FakeHub:
    def __init__(self, invoices, linked=None, fail=(), contacts=None):
        self.invoices, self.linked, self.fail = invoices, linked or {}, set(fail)
        self.contacts = contacts or {"BP0001CW": ["c1"], "BP0006CW": ["c6a", "c6b"]}
        self.links = []

    def search_invoices(self, since):
        self.since = since
        return [dict(i) for i in self.invoices]

    def contacts_with_bill_payer_code(self, code):
        return list(self.contacts.get(code, []))

    def associations(self, from_type, from_id, to_type):
        if from_type == "deal":                      # d1 labels c1; d2 labels someone else
            return {"d1": [{"id": "c1", "types": [{"typeId": BP}]}],
                    "d2": [{"id": "c2", "types": [{"typeId": BP}]}, {"id": "c1", "types": []}]}.get(from_id, [])
        return [{"id": i} for i in self.linked.get((from_id, to_type), [])]

    def link_invoice(self, invoice_id, to_type, to_id):
        self.links.append((invoice_id, to_type, to_id))
        if (invoice_id, to_id) in self.fail:
            raise HubSpotError("boom", status_code=500)


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        patcher = mock.patch.object(bp, "label_type_id", return_value=BP)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_it(self, hub, **kw):
        result = runner.run(hub, CHILDREN, lambda c: REGISTRY.get(c, []), pushed=PUSHED, payer_codes=CODES,
                            reports_dir=self.dir, sleep=lambda s: None, **kw)
        with Path(result["report"]).open() as handle:
            return {r["hubspot_invoice_id"]: r for r in csv.DictReader(handle)}

    def test_matching_and_listed_cases_dry_run_sends_nothing(self):
        hub = FakeHub([{"id": "1", "xero_invoice_id": "x1", "hs_number": "INV-1"},
                       {"id": "3", "hs_number": "INV-2"},                       # number in two of our companies
                       {"id": "4", "hs_number": "INV-5121"},                    # not ours
                       {"id": "5", "xero_invoice_id": "x4"}, {"id": "6", "xero_invoice_id": "x5"},
                       {"id": "7", "xero_invoice_id": "x6"},
                       {"id": "8", "xero_invoice_id": "x3"},                    # code with no contact
                       {"id": "10", "xero_invoice_id": "x-other", "hs_number": "INV-4"}])   # other Xero id
        rows = self.run_it(hub)
        self.assertEqual(hub.links, [])
        self.assertEqual({k: r["status"] for k, r in rows.items()},
                         {"1": "would_link", "3": "number_in_several_sites", "4": "not_ours",
                          "5": "no_bill_payer", "6": "no_bp_code", "7": "several_contacts_with_code",
                          "8": "no_contact_with_code", "10": "not_ours"})
        self.assertEqual(rows["1"]["deal_ids"], "d1")                            # d2 labels another contact
        self.assertEqual(hub.since, "1796083200000")                             # 2026-12-01 UTC

    def test_number_fallback_needs_unique_number_in_hubspot_and_the_same_amount(self):
        ok = self.run_it(FakeHub([{"id": "2", "hs_number": "INV-1", "hs_amount_billed": "120"}]))
        self.assertEqual(ok["2"]["status"], "would_link")
        other_company = self.run_it(FakeHub([{"id": "2", "hs_number": "INV-1", "hs_amount_billed": "75.5"}]))
        self.assertEqual(other_company["2"]["status"], "number_match_amount_differs")      # never linked
        twice = self.run_it(FakeHub([{"id": "2", "hs_number": "INV-1", "hs_amount_billed": "120"},
                                     {"id": "3", "hs_number": "INV-1", "hs_amount_billed": "120"}]))
        self.assertEqual({r["status"] for r in twice.values()}, {"number_in_several_sites"})
        no_total = self.run_it(FakeHub([{"id": "2", "hs_number": "INV-2", "hs_amount_billed": "1"}]))
        self.assertEqual(no_total["2"]["status"], "number_in_several_sites")

    def test_confirm_links_contact_and_labelled_deals_only_missing_ones(self):
        hub = FakeHub([{"id": "1", "xero_invoice_id": "x1"}, {"id": "2", "xero_invoice_id": "x2"},
                       {"id": "9", "hs_number": "INV-1", "hs_amount_billed": "120.00"}],
                      linked={("2", "contacts"): ["c1"], ("9", "contacts"): ["c1"], ("9", "deals"): ["d1"]})
        rows = self.run_it(hub, confirm=True)
        self.assertEqual(hub.links, [("1", "contacts", "c1"), ("1", "deals", "d1"), ("2", "deals", "d1")])
        self.assertEqual({k: r["status"] for k, r in rows.items()}, {"1": "linked", "2": "linked",
                                                                    "9": "already_linked"})

    def test_a_failed_link_is_marked_and_the_run_goes_on(self):
        hub = FakeHub([{"id": "1", "xero_invoice_id": "x1"}, {"id": "2", "xero_invoice_id": "x2"}],
                      fail={("1", "c1")})
        rows = self.run_it(hub, confirm=True)
        self.assertEqual(rows["1"]["status"], "failed")
        self.assertEqual(rows["2"]["status"], "linked")
        self.assertIn(("1", "deals", "d1"), hub.links)                          # the deal link still tried

    def test_a_read_failure_is_listed(self):
        class Boom(FakeHub):
            def contacts_with_bill_payer_code(self, code):
                raise HubSpotError("x", status_code=500)
        rows = self.run_it(Boom([{"id": "1", "xero_invoice_id": "x1"}]), confirm=True)
        self.assertEqual(rows["1"]["status"], "read_failed")


class WriterGuardTests(unittest.TestCase):
    def test_one_default_association_request_and_guards(self):
        w = HubSpotDealWriter.__new__(HubSpotDealWriter)
        w._call = mock.Mock(return_value={})
        w.link_invoice("11", "deals", "22")
        w._call.assert_called_once_with("POST", "/crm/v4/associations/invoices/deals/batch/associate/default",
                                        json_body={"inputs": [{"from": {"id": "11"}, "to": {"id": "22"}}]},
                                        attempts=1, ok_statuses=(200, 201, 204))
        for bad in (("11", "companies", "22"), ("11", "deals", "2x"), ("1/../x", "contacts", "22")):
            with self.assertRaises(ValueError):
                w.link_invoice(*bad)
        self.assertEqual(w._call.call_count, 1)


class StoreTests(unittest.TestCase):
    def test_old_store_gains_columns_and_pushed_invoices_reads_them(self):
        from actions.xero_sync import store
        path = Path(tempfile.mkdtemp()) / "x.sqlite3"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE invoices (famly_invoice_id TEXT PRIMARY KEY, site TEXT NOT NULL, invoice_no TEXT,"
                     " xero_invoice_id TEXT, status TEXT NOT NULL, note TEXT, total_cents INTEGER, fee_month TEXT,"
                     " fee_7100_cents INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)")
        conn.execute("INSERT INTO invoices (famly_invoice_id, site, xero_invoice_id, status, updated_at) "
                     "VALUES ('old', 'HDCW', 'x0', 'pushed', 'now')")
        conn.commit()
        conn.close()
        store.set_invoice("new", "HDCW", store.INV_PUSHED, path, xero_invoice_id="x9", xero_invoice_number="INV-9",
                          bill_payer_id="p9")
        got = {r["famly_invoice_id"]: r for r in store.pushed_invoices(path)}
        self.assertIsNone(got["old"]["bill_payer_id"])
        self.assertEqual((got["new"]["bill_payer_id"], got["new"]["xero_invoice_number"]), ("p9", "INV-9"))


if __name__ == "__main__":
    unittest.main()
