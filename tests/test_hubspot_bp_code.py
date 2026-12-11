"""hubspot-bp-code-sync (Drew 2026-12-11): BP code -> famly_bill_payer_code on the ONE contact with the Bill Payer
label on the payer's children's operations deals; empty only, never overwritten; ambiguous cases listed; shared
payers' code sent once; dry sends nothing; writer guard; codes from the store incl. shared."""

import csv
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions.hubspot_bp_code import runner
from core.hubspot import HubSpotDealWriter, HubSpotError

BP = 7          # Bill Payer label type id
OTHER = 1


class FakeHub:
    def __init__(self, deals, current=None, fail=(), emails=None):
        self.deals, self.current, self.fail, self.emails = deals, dict(current or {}), set(fail), emails or {}
        self.writes = []

    def associations(self, from_type, deal_id, to_type):
        return [{"id": cid, "types": [{"typeId": t} for t in types]} for cid, types in self.deals.get(deal_id, [])]

    def contact_bill_payer_codes(self, ids):
        return {i: {"code": self.current.get(i, ""), "emails": set(self.emails.get(i, ()))} for i in ids}

    def write_bill_payer_code(self, cid, code):
        self.writes.append((cid, code))
        if cid in self.fail:
            raise HubSpotError("boom", status_code=500)


REGISTRY = {"k1": ["d1"], "k2": ["d2"], "k3": ["d3"], "k4": [], "k5": ["d5"], "k6": ["d6"], "k7": ["d7"]}


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        patcher = mock.patch.object(runner, "label_type_id", return_value=BP)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_it(self, hub, codes, children, **kw):
        result = runner.run(hub, children, lambda c: REGISTRY.get(c, []), payer_codes=codes, reports_dir=self.dir,
                            sleep=lambda s: None, **kw)
        with Path(result["report"]).open() as handle:
            return result, {r["bill_payer_id"]: (r["status"], r["contact_id"]) for r in csv.DictReader(handle)}

    def test_rules_dry_run_sends_nothing(self):
        hub = FakeHub({"d1": [("c1", [BP]), ("c9", [OTHER])], "d2": [("c2", [BP])], "d3": [("c3", [OTHER])],
                       "d5": [("c5", [BP]), ("c6", [BP])]}, current={"c2": "BP0099CW"})
        codes = {f"p{i}": ("HDCW", f"BP000{i}CW") for i in range(1, 7)}
        children = {"p1": ["k1"], "p2": ["k2"], "p3": ["k3"], "p4": ["k4"], "p5": ["k5"]}       # p6 not in Famly
        _, rows = self.run_it(hub, codes, children)
        self.assertEqual(hub.writes, [])
        self.assertEqual(rows, {"p1": ("would_write", "c1"), "p2": ("conflict", "c2"),
                                "p3": ("no_bill_payer_label", ""), "p4": ("no_operations_deal", ""),
                                "p5": ("several_labelled_contacts", ""), "p6": ("payer_not_in_famly", "")})

    def test_confirm_writes_only_empty_never_overwrites(self):
        hub = FakeHub({"d1": [("c1", [BP])], "d2": [("c2", [BP])], "d3": [("c3", [BP])]},
                      current={"c2": "BP0002CW", "c3": "BP0042CW"})
        codes = {"p1": ("HDCW", "BP0001CW"), "p2": ("HDCW", "BP0002CW"), "p3": ("HDCW", "BP0003CW")}
        _, rows = self.run_it(hub, codes, {"p1": ["k1"], "p2": ["k2"], "p3": ["k3"]}, confirm=True)
        self.assertEqual(hub.writes, [("c1", "BP0001CW")])
        self.assertEqual({k: v[0] for k, v in rows.items()}, {"p1": "written", "p2": "already_set", "p3": "conflict"})

    def test_payer_whose_children_label_different_contacts_is_listed(self):
        hub = FakeHub({"d1": [("c1", [BP])], "d2": [("c2", [BP])]})
        _, rows = self.run_it(hub, {"p1": ("HDCW", "BP0001CW")}, {"p1": ["k1", "k2"]}, confirm=True)
        self.assertEqual(hub.writes, [])
        self.assertEqual(rows["p1"][0], "payer_contacts_differ")

    def test_siblings_on_one_contact_with_one_payer_written_once(self):
        hub = FakeHub({"d1": [("c1", [BP])], "d2": [("c1", [BP])]})
        _, rows = self.run_it(hub, {"p1": ("HDCW", "BP0001CW")}, {"p1": ["k1", "k2"]}, confirm=True)
        self.assertEqual(hub.writes, [("c1", "BP0001CW")])
        self.assertEqual(rows["p1"], ("written", "c1"))

    def test_shared_payers_same_code_sent_once_two_codes_on_one_contact_listed(self):
        hub = FakeHub({"d1": [("c1", [BP])], "d2": [("c1", [BP])], "d6": [("c6", [BP])], "d7": [("c6", [BP])]})
        codes = {"p1": ("HDCW", "BP0001CW"), "p1b": ("HDCW", "BP0001CW"),        # shared: same code
                 "p6": ("HDCW", "BP0006CW"), "p7": ("HDCW", "BP0007CW")}          # two codes, one contact
        _, rows = self.run_it(hub, codes, {"p1": ["k1"], "p1b": ["k2"], "p6": ["k6"], "p7": ["k7"]}, confirm=True)
        self.assertEqual(hub.writes, [("c1", "BP0001CW")])
        self.assertEqual({k: v[0] for k, v in rows.items()}, {"p1": "written", "p1b": "written",
                                                             "p6": "contact_has_several_codes",
                                                             "p7": "contact_has_several_codes"})

    def test_failed_write_and_failed_read_listed(self):
        class Boom(FakeHub):
            def associations(self, *a):
                if a[1] == "d2":
                    raise HubSpotError("x", status_code=500)
                return super().associations(*a)
        hub = Boom({"d1": [("c1", [BP])]}, fail={"c1"})
        _, rows = self.run_it(hub, {"p1": ("HDCW", "BP0001CW"), "p2": ("HDCW", "BP0002CW")},
                              {"p1": ["k1"], "p2": ["k2"]}, confirm=True)
        self.assertEqual({k: v[0] for k, v in rows.items()}, {"p1": "failed", "p2": "read_failed"})

    def test_codes_from_store_include_shared_payers(self):
        from actions.xero_sync import store
        path = self.dir / "x.sqlite3"
        store.allocate("p1", "HDCW", "CW", path)
        store.mark_linked("p1", "x1", path)
        store.allocate("p4", "HDCW", "CW", path)                      # pending, not linked in Xero yet
        store.mark_held("p2", "HDCW", "note", path)
        store.set_shared("p3", "p1", "HDCW", path)
        self.assertEqual(runner.codes(path), {"p1": ("HDCW", "BP0001CW"), "p3": ("HDCW", "BP0001CW")})

    def test_contact_also_reached_by_an_ambiguous_payer_is_listed(self):
        hub = FakeHub({"d1": [("c1", [BP])], "d2": [("c2", [BP])], "d3": [("c1", [BP])]})
        _, rows = self.run_it(hub, {"p1": ("HDCW", "BP0001CW"), "p2": ("HDCW", "BP0002CW")},
                              {"p1": ["k1", "k2"], "p2": ["k3"]}, confirm=True)
        self.assertEqual(hub.writes, [])
        self.assertEqual(rows["p2"][0], "contact_in_ambiguous_payer")

    def test_two_famly_payers_on_one_contact_resolved_by_email(self):
        hub = FakeHub({"d1": [("c1", [BP])], "d2": [("c2", [BP])], "d3": [("c3", [BP])]},
                      emails={"c1": {"mum@x.com"}, "c2": {"dad@x.com"}, "c3": {"a@x.com", "b@x.com"}})
        codes = {"p1": ("HDCW", "BP0001CW"), "p1x": ("HDCW", "BP0011CW"),      # c1: mum matches p1
                 "p2": ("HDCW", "BP0002CW"), "p2x": ("HDCW", "BP0012CW"),      # c2: neither matches
                 "p3": ("HDCW", "BP0003CW"), "p3x": ("HDCW", "BP0013CW")}      # c3: both match
        children = {"p1": ["k1"], "p1x": ["k1"], "p2": ["k2"], "p2x": ["k2"], "p3": ["k3"], "p3x": ["k3"]}
        emails = {"p1": " Mum@X.com", "p1x": "dad@x.com", "p2": "z@x.com", "p2x": "", "p3": "a@x.com",
                  "p3x": "b@x.com"}
        result = runner.run(hub, children, lambda c: REGISTRY.get(c, []), payer_codes=codes, payer_emails=emails,
                            reports_dir=self.dir, sleep=lambda s: None, confirm=True)
        with Path(result["report"]).open() as handle:
            rows = {r["bill_payer_id"]: r["status"] for r in csv.DictReader(handle)}
        self.assertEqual(hub.writes, [("c1", "BP0001CW")])
        self.assertEqual(rows, {"p1": "written", "p1x": "extra_famly_payer", "p2": "contact_has_several_codes",
                                "p2x": "contact_has_several_codes", "p3": "contact_has_several_codes",
                                "p3x": "contact_has_several_codes"})
        self.assertNotIn("@x.com", Path(result["report"]).read_text())

    def test_an_unreadable_famly_site_stops_before_any_write(self):
        from actions.hubspot_bp_code import cli
        with mock.patch("integrations.catalogue.load_sites", return_value={"HDCW": {"institutionId": "s1"}}), \
                mock.patch("actions.xero_sync.contacts.read_bill_payers", side_effect=RuntimeError("famly down")):
            with self.assertRaises(RuntimeError):
                cli.payer_children(object(), sites=["HDCW"])
        with mock.patch("integrations.catalogue.load_sites", return_value={}):
            with self.assertRaises(RuntimeError):
                cli.payer_children(object(), sites=["HDCW"])


class WriterGuardTests(unittest.TestCase):
    def test_one_patch_of_the_code_only_malformed_refused(self):
        w = HubSpotDealWriter.__new__(HubSpotDealWriter)
        w._call = mock.Mock(return_value={})
        w.write_bill_payer_code("42", " bp0001cw ")
        w._call.assert_called_once_with("PATCH", "/crm/v3/objects/contacts/42",
                                        json_body={"properties": {"famly_bill_payer_code": "BP0001CW"}}, attempts=1)
        for bad in ("", None, "BP1CW", "X0001CW", "BP0001CW; drop"):
            with self.assertRaises(ValueError):
                w.write_bill_payer_code("42", bad)
        self.assertEqual(w._call.call_count, 1)


if __name__ == "__main__":
    unittest.main()
