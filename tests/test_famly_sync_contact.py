"""Famly -> HubSpot contact sync: parental filter, contact match (reference, email, never guess), field diff, blanks,
modes, Bill Payer label move (single payer only, add then remove, read back), several payers flag, writer guards."""

import csv
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions.famly_webhook import child_sync, contact_sync, store
from actions.onboard_dry_run.bill_payers import Payer
from core.hubspot import HubSpotDealWriter, HubSpotError

CHILD = "11111111-2222-3333-4444-555555555555"
MUM, DAD, GRAN = "aaaaaaaa-0000-0000-0000-000000000001", "aaaaaaaa-0000-0000-0000-000000000002", \
    "aaaaaaaa-0000-0000-0000-000000000003"
OPS = "5001"
HS_MUM, HS_DAD = "701", "702"
STAGES = {"s_ops": ("Operations", "Enrolled")}
BP = {"typeId": 91, "label": "Bill Payer", "category": "USER_DEFINED"}
PRIMARY = {"typeId": 3, "label": None, "category": "HUBSPOT_DEFINED"}


def contact_node(cid, first, last, email, relation="Mother", phones=(("07700 900123", "MOBILE"),),
                 address=("1 High St", "EC1A 1BB", "London")):
    return {"id": cid, "name": {"firstName": first, "lastName": last}, "email": email,
            "phoneNumbers": [{"value": v, "phoneType": t} for v, t in phones],
            "address": dict(zip(("street", "zip", "city"), address)) if address else None,
            "records": [{"key": "RELATION", "value": relation}]}


def hs_props(first, last, mail, **over):
    base = {"firstname": first, "lastname": last, "email": mail, "mobilephone": "+447700900123",
            "address": "1 High St", "zip": "ec1a1bb", "city": "London"}
    base.update(over)
    return base


class FakeGql:
    def __init__(self, contacts, refs=None):
        self.contacts, self.refs = contacts, refs or {}

    def execute(self, query_path, variables, operation_name):
        if operation_name == child_sync.OPERATION:
            return {"data": {"children": {"listByChildIds": {"result": [{
                "id": CHILD, "name": {"firstName": "Alice", "lastName": "Smith"},
                "externalSystemsReferences": [{"system": "HUBSPOT", "foreignId": OPS}]}]}}}}
        if operation_name == contact_sync.OPERATION:
            return {"data": {"contacts": {"list": {"result": self.contacts, "next": None}}}}
        if operation_name == "OnboardContactByReference":
            ids = self.refs.get(variables["foreignId"], [])
            return {"data": {"contacts": {"listByExternalSystemReference": {
                "result": [{"id": i, "childIds": [CHILD]} for i in ids]}}}}
        raise AssertionError(operation_name)


class FakeHub:
    def __init__(self, contacts, links, fail=None):
        self.contacts, self.links, self.fail, self.calls = contacts, links, fail or set(), []

    def stage_names(self):
        return STAGES

    def get_deal(self, deal_id, extra_properties=()):
        assert "location_of_interest" in extra_properties
        return {"dealstage": "s_ops", "famly_childid": CHILD, "location_of_interest": "City"}

    def get_contact(self, cid):
        return dict(self.contacts[cid])

    def associations(self, from_type, from_id, to_type):
        assert (from_type, from_id, to_type) == ("deal", OPS, "contact")
        return [{"id": cid, "types": [dict(t) for t in types]} for cid, types in self.links.items()]

    def association_labels(self, from_type, to_type):
        return [BP] if (from_type, to_type) == ("deal", "contact") else []

    def write_contact_details(self, cid, props):
        self.calls.append(("patch", cid, props))
        if "patch" in self.fail:
            raise HubSpotError("boom", status_code=500)

    def add_bill_payer_label(self, deal_id, cid, label, keep_types=()):
        self.calls.append(("add", cid))
        if "add" in self.fail:
            raise HubSpotError("boom", status_code=500)
        self.links[cid] = list(self.links[cid]) + [BP]

    def remove_bill_payer_label(self, deal_id, cid, label):
        self.calls.append(("remove", cid))
        if "remove" in self.fail:
            raise HubSpotError("boom", status_code=500)
        self.links[cid] = [t for t in self.links[cid] if t["typeId"] != BP["typeId"]]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "sync.sqlite3"
        self.blanks = self.tmp / "blanks.csv"
        self.posts = []
        self.payers = [Payer(id="bp1", email="mum@example.com", children={CHILD: 1.0})]
        patcher = mock.patch("actions.onboard_dry_run.derive.site_for_location", return_value=("city", "site-1"))
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"FAMLY_SYNC_BILL_PAYER": "on"})
        env.start()
        self.addCleanup(env.stop)

    def run_sync(self, famly, hub_contacts, links, contact_ids=(MUM,), mode="live", refs=None, fail=None):
        self.hub = FakeHub(hub_contacts, links, fail)
        return contact_sync.sync_child_contacts(
            CHILD, list(contact_ids), mode, FakeGql(famly, refs), self.hub, lambda c: [],
            lambda site: list(self.payers), self.posts.append, self.db, self.blanks)

    def default(self, **mum_over):
        famly = [contact_node(MUM, "Jane", "Smith", "mum@example.com"),
                 contact_node(DAD, "John", "Smith", "dad@example.com", relation="Father", phones=())]
        hub = {HS_MUM: hs_props("Jane", "Smith", "mum@example.com", **mum_over),
               HS_DAD: hs_props("John", "Smith", "dad@example.com", mobilephone="", address="", zip="", city="")}
        links = {HS_MUM: [PRIMARY, BP], HS_DAD: [PRIMARY]}
        return famly, hub, links

    def patches(self):
        return [c for c in self.hub.calls if c[0] == "patch"]


class FieldSyncTests(Base):
    def test_equal_values_send_nothing(self):
        famly, hub, links = self.default(mobilephone="07700 900 123", email="old@example.com",
                                         hs_additional_emails="MUM@example.com")
        out = self.run_sync(famly, hub, links)
        self.assertEqual(out[MUM], (store.DONE, "no_change bp:bill_payer_label_ok"))
        self.assertEqual(self.hub.calls, [])

    def test_only_differing_fields_patched_with_famly_values(self):
        famly, hub, links = self.default(firstname="Janet", email="other@example.com", address="2 Low Rd",
                                         mobilephone="+447700900999")
        famly[0]["email"] = " Mum@Example.com "
        status, note = self.run_sync(famly, hub, links, refs={HS_MUM: [MUM]})[MUM]
        self.assertEqual(status, store.DONE)
        self.assertEqual(self.patches(), [("patch", HS_MUM, {"firstname": "Jane", "email": "mum@example.com",
                                                              "address": "1 High St", "mobilephone": "07700 900123"})])
        self.assertTrue(note.startswith("patched:address,email,firstname,mobilephone"))

    def test_blank_in_famly_is_never_cleared_and_listed_once(self):
        famly, hub, links = self.default(phone="020 7946 0000")
        famly[0]["name"]["lastName"] = ""
        famly[0]["address"] = None
        for _ in range(2):
            status, note = self.run_sync(famly, hub, links)[MUM]
        self.assertEqual((status, self.patches()), (store.DONE, []))
        self.assertIn("blank:address,city,lastname,zip", note)       # `phone` not blank: Famly has a mobile
        rows = list(csv.DictReader(self.blanks.read_text().splitlines()))
        self.assertEqual(sorted(r["property"] for r in rows), ["address", "city", "lastname", "zip"])
        self.assertNotIn("Smith", self.blanks.read_text())

    def test_only_parental_contacts_go_to_hubspot(self):
        famly, hub, links = self.default(firstname="X")
        famly.append(contact_node(GRAN, "Gran", "Smith", "gran@example.com", relation="Grandparent"))
        for relation, expected in (("Grandparent", "not_parental"), ("", "not_parental")):
            famly[0]["records"] = [{"key": "RELATION", "value": relation}]
            out = self.run_sync(famly, hub, links, contact_ids=(MUM, GRAN))
            self.assertEqual(out[MUM][1].split()[0], expected)
            self.assertEqual(out[GRAN][1].split()[0], "not_parental")
            self.assertEqual(self.patches(), [])
        famly[0]["records"] = [{"key": "RELATION", "value": "Parent"}]   # what our workers write: synced
        self.run_sync(famly, hub, links)
        self.assertEqual(self.patches(), [("patch", HS_MUM, {"firstname": "Jane"})])

    def test_match_by_reference_first_then_email_never_guess(self):
        famly, hub, links = self.default(email="changed@example.com")
        out = self.run_sync(famly, hub, links)                 # no reference, email differs: no match
        self.assertEqual(out[MUM][0:1] + (out[MUM][1].split()[0],), (store.SKIPPED, "no_hubspot_contact"))
        self.run_sync(famly, hub, links, refs={HS_MUM: [MUM]})  # the reference finds it: email PATCHed
        self.assertEqual(self.patches(), [("patch", HS_MUM, {"email": "mum@example.com"})])
        out = self.run_sync(famly, hub, links, refs={HS_MUM: [MUM], HS_DAD: [MUM]})
        self.assertEqual(out[MUM][1].split()[0], "several_hubspot_contacts")
        self.assertEqual(self.patches(), [])
        out = self.run_sync(famly, hub, links, contact_ids=(GRAN,))
        self.assertEqual(out[GRAN][1].split()[0], "contact_not_on_child")

    def test_dry_mode_and_patch_failure(self):
        famly, hub, links = self.default(firstname="Janet")
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY, BP]
        out = self.run_sync(famly, hub, links, mode="dry")
        self.assertEqual(out[MUM], (store.DONE, "dry:firstname bp:dry:bill_payer_label"))
        self.assertEqual(self.hub.calls, [])
        famly, hub, links = self.default(firstname="Janet")
        out = self.run_sync(famly, hub, links, fail={"patch"})
        self.assertEqual(out[MUM][0], store.FAILED)
        self.assertTrue(out[MUM][1].startswith("patch_failed:firstname"))
        self.assertEqual(len(self.patches()), 1)                 # never retried


class BillPayerTests(Base):
    def test_label_moves_to_famly_payer_add_then_remove_read_back(self):
        famly, hub, links = self.default()
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY, BP]
        out = self.run_sync(famly, hub, links)
        self.assertEqual(self.hub.calls, [("add", HS_MUM), ("remove", HS_DAD)])
        self.assertTrue(out[MUM][1].endswith("bp:bill_payer_label_moved"))
        self.assertEqual(len(self.posts), 1)
        self.assertIn("Jane Smith", self.posts[0])
        self.assertNotIn("mum@example.com", self.posts[0])

    def test_switch_off_moves_nothing(self):
        famly, hub, links = self.default()
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY, BP]
        with mock.patch.dict(os.environ, {"FAMLY_SYNC_BILL_PAYER": "off"}):
            out = self.run_sync(famly, hub, links)
        self.assertEqual((self.hub.calls, self.posts), ([], []))
        self.assertTrue(out[MUM][1].endswith("bp:dry:bill_payer_label"))

    def test_add_failure_removes_nothing(self):
        famly, hub, links = self.default()
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY, BP]
        out = self.run_sync(famly, hub, links, fail={"add"})
        self.assertEqual(self.hub.calls, [("add", HS_MUM)])
        self.assertTrue(out[MUM][1].endswith("bp:bill_payer_label_write_failed"))
        self.assertEqual(self.posts, [])
        famly, hub, links = self.default()
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY, BP]
        out = self.run_sync(famly, hub, links, fail={"remove"})     # added, old not removed: a person is told
        self.assertEqual(self.hub.calls, [("add", HS_MUM), ("remove", HS_DAD)])
        self.assertTrue(out[MUM][1].endswith("bp:bill_payer_label_write_failed"))
        self.assertEqual(len(self.posts), 1)
        self.assertIn("partly moved", self.posts[0])

    def test_duplicate_famly_parent_matching_one_hubspot_contact_is_refused(self):
        famly, hub, links = self.default(firstname="Janet")
        famly.append(contact_node(GRAN, "Jane", "Smyth", "mum@example.com"))      # a duplicate of mum
        out = self.run_sync(famly, hub, links, contact_ids=(MUM, GRAN))
        self.assertEqual(out[MUM][1].split()[0], "several_famly_contacts")
        self.assertEqual(out[GRAN][1].split()[0], "several_famly_contacts")
        self.assertEqual(self.patches(), [])

    def test_several_payers_flag_once_and_no_label_write(self):
        famly, hub, links = self.default()
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY, BP]
        self.payers.append(Payer(id="bp2", email="dad@example.com", children={CHILD: 1.0}))
        self.run_sync(famly, hub, links, mode="dry")              # dry: neither posted nor recorded
        self.assertEqual(self.posts, [])
        for _ in range(2):
            out = self.run_sync(famly, hub, links)
            self.assertTrue(out[MUM][1].endswith("bp:several_famly_payers"))
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(len(self.posts), 1)                      # flagged once
        self.payers.pop()                                         # back to one payer: flag cleared
        self.payers.append(Payer(id="bp2", email="dad@example.com", children={CHILD: 0.0}))
        self.run_sync(famly, hub, links)
        self.assertTrue(store.flag_once(CHILD, contact_sync.SEVERAL_PAYERS, path=self.db))

    def test_payer_not_matched_or_not_parental_moves_nothing(self):
        famly, hub, links = self.default()
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY, BP]
        cases = [("nobody@example.com", "Mother", "bill_payer_contact_not_on_child"),
                 ("mum@example.com", "Grandparent", "bill_payer_not_parental")]
        for email, relation, code in cases:
            with self.subTest(code=code):
                self.payers[0] = Payer(id="bp1", email=email, children={CHILD: 1.0})
                famly[0]["records"] = [{"key": "RELATION", "value": relation}]
                out = self.run_sync(famly, hub, links, contact_ids=(DAD,))
                self.assertTrue(out[DAD][1].endswith("bp:" + code))
                self.assertEqual([c for c in self.hub.calls if c[0] != "patch"], [])


class RunAndWriterTests(Base):
    def test_run_chains_contacts_under_one_lock_and_logs_no_values(self):
        famly, hub, links = self.default(firstname="Janet")
        store.enqueue("e1", "hdcity", "Contact", "Updated", CHILD, MUM, path=self.db)
        store.enqueue("e2", "hdcity", "Contact", "Updated", CHILD, MUM, path=self.db)
        store.enqueue("e3", "hdcity", "Contact", "Updated", None, MUM, path=self.db)
        fake = FakeHub(hub, links)

        def then(limit, mode, store_path):
            return contact_sync.drain(limit=limit, mode=mode, gql=FakeGql(famly), hubspot=fake,
                                      registry_deals=lambda c: [], scan_payers=lambda s: list(self.payers),
                                      post=self.posts.append, store_path=store_path, blanks_path=self.blanks)

        with self.assertLogs("actions.famly_webhook.contact_sync", logging.INFO) as logs:
            out = child_sync.run(mode="live", store_path=self.db, then=then)
        self.assertEqual(out["contacts"], {"contacts": 1, "no_ids": 1, store.DONE: 1})
        self.assertEqual(fake.calls, [("patch", HS_MUM, {"firstname": "Jane"})])
        text = "\n".join(logs.output)
        for value in ("Jane", "Smith", "example.com", "07700"):
            self.assertNotIn(value, text)
        self.assertEqual(store.queued_events("Contact", path=self.db), [])

    def test_writer_guards_and_single_attempt(self):
        session = mock.Mock()
        session.patch.return_value = mock.Mock(status_code=500, headers={})
        session.post.side_effect = [mock.Mock(status_code=201, json=lambda: {}), mock.Mock(status_code=204)]
        writer = HubSpotDealWriter(token="t", session=session, sleep=lambda s: None)
        for bad in ({"hs_lead_status": "x"}, {}, {"firstname": " "}, {"date_of_birth": "2020-01-01"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                writer.write_contact_details(HS_MUM, bad)
        with self.assertRaises(HubSpotError):
            writer.write_contact_details(HS_MUM, {"firstname": "Jane"})
        self.assertEqual(session.patch.call_count, 1)             # never retried
        other = {"typeId": 5, "label": "Parent", "category": "USER_DEFINED"}
        with self.assertRaises(ValueError):
            writer.add_bill_payer_label(OPS, HS_MUM, other)
        with self.assertRaises(ValueError):
            writer.remove_bill_payer_label(OPS, HS_MUM, other)
        self.assertEqual(session.post.call_count, 0)
        writer.add_bill_payer_label(OPS, HS_MUM, BP, keep_types=[PRIMARY, BP])
        self.assertTrue(session.post.call_args.args[0].endswith("/crm/v4/associations/deal/contact/batch/create"))
        self.assertEqual(session.post.call_args.kwargs["json"]["inputs"],
                         [{"from": {"id": OPS}, "to": {"id": HS_MUM},
                           "types": [{"associationCategory": "USER_DEFINED", "associationTypeId": 91},
                                     {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 3}]}])
        writer.remove_bill_payer_label(OPS, HS_DAD, BP)
        self.assertTrue(session.post.call_args.args[0].endswith("/crm/v4/associations/deal/contact/batch/labels/archive"))
        self.assertEqual(session.post.call_args.kwargs["json"]["inputs"][0]["to"], {"id": HS_DAD})
        self.assertEqual(session.post.call_args.kwargs["json"]["inputs"][0]["types"],
                         [{"associationCategory": "USER_DEFINED", "associationTypeId": 91}])


if __name__ == "__main__":
    unittest.main()
