"""Famly -> HubSpot contact sync: parental filter, contact match (reference, email, never guess), field diff, blanks,
modes, Bill Payer label move (single payer only, remove then add, read back), several payers flag, writer guards."""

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
STAGES = {"s_ops": ("Operations", "Enrolled"), "s_adhoc": ("Ad Hoc", "Approved")}
BP = {"typeId": 91, "label": "Bill Payer", "category": "USER_DEFINED"}
PRIMARY = {"typeId": 3, "label": None, "category": "HUBSPOT_DEFINED"}


def contact_node(cid, first, last, email, relation="Mother", phones=(("07700 900123", "MOBILE"),),
                 address=("1 High St", "EC1A 1BB", "London")):
    return {"id": cid, "name": {"firstName": first, "lastName": last}, "email": email,
            "phoneNumbers": [{"value": v, "phoneType": t} for v, t in phones],
            "address": dict(zip(("street", "zip", "city"), address)) if address else None,
            "records": [{"key": "RELATION", "value": relation}]}


def hs_props(first, last, mail, **over):
    base = {"firstname": first, "lastname": last, "email": mail, "phone": "+447700900123",
            "mobilephone": "+447700900123",
            "address": "1 High St", "zip": "ec1a1bb", "city": "London"}
    base.update(over)
    return base


SIB, SIB_OPS = "sib-child", "6001"


class FakeGql:
    """`siblings`: {child id: [contact nodes]} for a sibling child; `refs`: {hubspot id: [famly ids]}."""

    def __init__(self, contacts, refs=None, siblings=None):
        self.contacts, self.refs, self.siblings = contacts, refs or {}, siblings or {}

    def execute(self, query_path, variables, operation_name):
        child = (variables.get("childIds") or [CHILD])[0]
        if operation_name == child_sync.OPERATION:
            name = {"firstName": "Alice", "lastName": "Smith"} if child == CHILD else \
                {"firstName": "Bob", "lastName": "Smith"}
            return {"data": {"children": {"listByChildIds": {"result": [{
                "id": child, "name": name,
                "externalSystemsReferences": [{"system": "HUBSPOT", "foreignId": OPS}]}]}}}}
        if operation_name == contact_sync.OPERATION:
            result = self.contacts if child == CHILD else self.siblings.get(child, [])
            return {"data": {"contacts": {"list": {"result": result, "next": None}}}}
        if operation_name == "OnboardContactByReference":
            ids = self.refs.get(variables["foreignId"], [])
            return {"data": {"contacts": {"listByExternalSystemReference": {
                "result": [{"id": i, "childIds": [CHILD]} for i in ids]}}}}
        raise AssertionError(operation_name)


class FakeHub:
    """`contact_deals`: {hubspot contact id: [other deal ids]}; `deals`: {deal id: deal props} for those."""

    def __init__(self, contacts, links, fail=None, contact_deals=None, deals=None):
        self.contacts, self.links, self.fail, self.calls = contacts, links, fail or set(), []
        self.contact_deals, self.deals = contact_deals or {}, deals or {}

    def stage_names(self):
        return STAGES

    def get_deal(self, deal_id, extra_properties=()):
        if deal_id in self.deals:
            return dict(self.deals[deal_id])
        assert "location_of_interest" in extra_properties
        return {"dealstage": "s_ops", "famly_childid": CHILD, "location_of_interest": "City"}

    def get_contact(self, cid):
        return dict(self.contacts[cid])

    def associations(self, from_type, from_id, to_type):
        if from_type == "contact":
            assert to_type == "deal"
            return [{"id": d, "types": []} for d in [OPS, *self.contact_deals.get(from_id, [])]]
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
        if any(c != cid and any(t["typeId"] == BP["typeId"] for t in ts) for c, ts in self.links.items()):
            raise HubSpotError("failed with HTTP 207", status_code=207)   # HubSpot: one Bill Payer per deal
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

    def run_sync(self, famly, hub_contacts, links, contact_ids=(MUM,), mode="live", refs=None, fail=None,
                 contact_deals=None, deals=None, siblings=None):
        self.hub = FakeHub(hub_contacts, links, fail, contact_deals, deals)
        return contact_sync.sync_child_contacts(
            CHILD, list(contact_ids), mode, FakeGql(famly, refs, siblings), self.hub, lambda c: [],
            lambda site: list(self.payers), self.posts.append, self.db, self.blanks)

    def default(self, **mum_over):
        famly = [contact_node(MUM, "Jane", "Smith", "mum@example.com"),
                 contact_node(DAD, "John", "Smith", "dad@example.com", relation="Father", phones=())]
        hub = {HS_MUM: hs_props("Jane", "Smith", "mum@example.com", **mum_over),
               HS_DAD: hs_props("John", "Smith", "dad@example.com", phone="", mobilephone="", address="", zip="",
                                city="")}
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
        famly, hub, links = self.default(work_number="020 7946 0000")
        famly[0]["name"]["lastName"] = ""
        famly[0]["address"] = None
        for _ in range(2):
            status, note = self.run_sync(famly, hub, links)[MUM]
        self.assertEqual((status, self.patches()), (store.DONE, []))
        self.assertIn("blank:address,city,lastname,zip", note)   # `work_number` not blank: Famly has a mobile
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
        self.assertEqual(out[MUM], (store.DRY_CHECKED, "dry:firstname bp:dry:bill_payer_label"))
        self.assertEqual(self.hub.calls, [])
        famly, hub, links = self.default(firstname="Janet")
        out = self.run_sync(famly, hub, links, fail={"patch"})
        self.assertEqual(out[MUM][0], store.FAILED)
        self.assertTrue(out[MUM][1].startswith("patch_failed:firstname"))
        self.assertEqual(len(self.patches()), 1)                 # never retried


class BillPayerTests(Base):
    def test_label_moves_to_famly_payer_remove_then_add_read_back(self):
        famly, hub, links = self.default()
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY, BP]
        out = self.run_sync(famly, hub, links)
        self.assertEqual(self.hub.calls, [("remove", HS_DAD), ("add", HS_MUM)])   # one Bill Payer per deal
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

    def test_removal_failure_adds_nothing_and_add_failure_after_removal_is_flagged_once(self):
        famly, hub, links = self.default()
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY, BP]
        out = self.run_sync(famly, hub, links, fail={"remove"})
        self.assertEqual(self.hub.calls, [("remove", HS_DAD)])       # never retried, nothing added
        self.assertTrue(out[MUM][1].endswith("bp:bill_payer_label_write_failed"))
        self.assertEqual(self.posts, [])                             # the old payer still has it
        famly, hub, links = self.default()
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY, BP]
        out = self.run_sync(famly, hub, links, fail={"add"})        # removed, not added: no payer now
        self.assertEqual(self.hub.calls, [("remove", HS_DAD), ("add", HS_MUM)])
        self.assertTrue(out[MUM][1].endswith("bp:bill_payer_label_write_failed"))
        self.assertEqual(len(self.posts), 1)
        self.assertIn("removed but not set", self.posts[0])
        self.assertIn("Alice Smith", self.posts[0])

    def test_add_without_an_old_payer_failing_posts_nothing(self):
        famly, hub, links = self.default()
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY]
        out = self.run_sync(famly, hub, links, fail={"add"})
        self.assertEqual((self.hub.calls, self.posts), ([("add", HS_MUM)], []))
        self.assertTrue(out[MUM][1].endswith("bp:bill_payer_label_write_failed"))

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


SIB_MUM = "aaaaaaaa-0000-0000-0000-000000000009"


class PhoneAndSiblingTests(Base):
    """Drew 2026-12-03: Famly MOBILE -> phone + mobilephone, WORK -> work_number; sibling conflicts skipped."""

    def test_mobile_goes_to_phone_and_mobilephone_work_to_work_number(self):
        famly, hub, links = self.default(phone="", mobilephone="+447700900999", work_number="")
        famly[0]["phoneNumbers"].append({"value": "020 7946 0000", "phoneType": "WORK"})
        self.run_sync(famly, hub, links)
        self.assertEqual(self.patches(), [("patch", HS_MUM, {"phone": "07700 900123", "mobilephone": "07700 900123",
                                                              "work_number": "020 7946 0000"})])
        self.assertNotIn("work_contact_number", [p for p, _ in contact_sync.FIELDS])

    def sibling(self, email="mum@example.com", first="Jane", stage="s_ops"):
        return {"contact_deals": {HS_MUM: [SIB_OPS]},
                "deals": {SIB_OPS: {"dealstage": stage, "famly_childid": SIB}},
                "siblings": {SIB: [contact_node(SIB_MUM, first, "Smith", email)]}}

    def test_sibling_disagreeing_field_is_not_patched_and_flagged_once(self):
        famly, hub, links = self.default(firstname="Janet", address="2 Low Rd")
        for _ in range(2):
            out = self.run_sync(famly, hub, links, **self.sibling(first="Janey"))
            self.assertEqual(self.patches(), [("patch", HS_MUM, {"address": "1 High St"})])
        self.assertIn("sibling_conflict:firstname", out[MUM][1])
        flags = [p for p in self.posts if "Siblings" in p]
        self.assertEqual(len(flags), 1)
        self.assertIn("Bob Smith", flags[0])
        self.assertIn("firstname", flags[0])
        self.assertNotIn("Janey", flags[0])

    def test_sibling_that_agrees_or_is_not_an_operations_deal_does_not_block(self):
        famly, hub, links = self.default(firstname="Janet")
        self.run_sync(famly, hub, links, **self.sibling())
        self.assertEqual(self.patches(), [("patch", HS_MUM, {"firstname": "Jane"})])
        famly, hub, links = self.default(firstname="Janet")
        self.run_sync(famly, hub, links, **self.sibling(first="Janey", stage="s_adhoc"))
        self.assertEqual(self.patches(), [("patch", HS_MUM, {"firstname": "Jane"})])

    def test_sibling_without_a_matching_famly_contact_does_not_block(self):
        famly, hub, links = self.default(firstname="Janet")
        self.run_sync(famly, hub, links, **self.sibling(email="someone@example.com", first="Janey"))
        self.assertEqual(self.patches(), [("patch", HS_MUM, {"firstname": "Jane"})])

    def test_all_fields_conflicting_patches_nothing_and_dry_posts_nothing(self):
        famly, hub, links = self.default(firstname="Janet")
        out = self.run_sync(famly, hub, links, mode="dry", **self.sibling(first="Janey"))
        self.assertEqual(out[MUM][0], store.DRY_CHECKED)          # stays queued: live posts the flag
        self.assertTrue(out[MUM][1].startswith("dry:no_change sibling_conflict:firstname"))
        self.assertEqual((self.hub.calls, self.posts), ([], []))
        out = self.run_sync(famly, hub, links, **self.sibling(first="Janey"))
        self.assertEqual(out[MUM][0], store.DONE)
        self.assertEqual((self.patches(), len(self.posts)), ([], 1))

    def test_sibling_read_failure_patches_nothing(self):
        famly, hub, links = self.default(firstname="Janet")
        with mock.patch.object(contact_sync, "read_contacts", side_effect=[
                {c["id"]: contact_sync.FamlyContact(c) for c in famly}, RuntimeError("down")]):
            out = self.run_sync(famly, hub, links, **self.sibling())
        self.assertEqual(out[MUM][0], store.FAILED)
        self.assertTrue(out[MUM][1].startswith("sibling_check_failed"))
        self.assertEqual(self.patches(), [])


class ContactDryQueueTests(Base):
    def drain(self, mode, famly, hub, links):
        self.fake = FakeHub(hub, links)
        return contact_sync.drain(limit=200, mode=mode, gql=FakeGql(famly), hubspot=self.fake,
                                  registry_deals=lambda c: [], scan_payers=lambda s: list(self.payers),
                                  post=self.posts.append, store_path=self.db, blanks_path=self.blanks)

    def rows(self):
        with store.connect(self.db) as conn:
            return {r["event_id"]: (r["status"], r["note"]) for r in conn.execute("SELECT * FROM famly_events")}

    def test_dry_would_patch_stays_queued_skipped_by_dry_then_patched_once_live(self):
        famly, hub, links = self.default(firstname="Janet")
        store.enqueue("e1", "hdcity", "Contact", "Updated", CHILD, MUM, path=self.db)
        self.drain("dry", famly, hub, links)
        self.assertEqual(self.rows()["e1"][0], store.QUEUED)
        self.assertTrue(self.rows()["e1"][1].startswith("dry:firstname"))
        self.assertEqual(self.drain("dry", famly, hub, links), {"contacts": 0, "no_ids": 0})
        self.drain("live", famly, hub, links)
        self.assertEqual(self.fake.calls, [("patch", HS_MUM, {"firstname": "Jane"})])
        self.assertEqual(self.rows()["e1"][0], store.DONE)

    def test_dry_label_move_keeps_an_unchanged_contact_queued_but_live_with_switch_off_finishes(self):
        famly, hub, links = self.default()
        links[HS_MUM], links[HS_DAD] = [PRIMARY], [PRIMARY, BP]
        store.enqueue("e1", "hdcity", "Contact", "Updated", CHILD, MUM, path=self.db)
        self.drain("dry", famly, hub, links)
        self.assertEqual(self.rows()["e1"], (store.QUEUED, "dry:no_change bp:dry:bill_payer_label"))
        with mock.patch.dict(os.environ, {"FAMLY_SYNC_BILL_PAYER": "off"}):
            self.drain("live", famly, hub, links)
        self.assertEqual(self.rows()["e1"][0], store.DONE)
        self.assertEqual(self.fake.calls, [])


class ContactProbeTests(Base):
    """famly-sync-contact-probe: test deals only; one PATCH / one label move, each read back."""

    def probe(self, step, contact_id=None, confirm=False, deal=OPS, fail=None):
        from actions.famly_webhook import contact_probe

        famly, hub, links = self.default()
        self.hub = FakeHub(hub, links, fail)
        self.hub.get_contact = lambda cid: dict(self.hub.contacts[cid])
        orig = self.hub.write_contact_details

        def write(cid, props):
            orig(cid, props)
            self.hub.contacts[cid].update(props)
        self.hub.write_contact_details = write
        return contact_probe.run(deal, step, hubspot=self.hub, test_deals={OPS}, contact_id=contact_id,
                                 confirm=confirm, out=lambda s: None, reports_dir=self.tmp)

    def test_refuses_a_deal_not_on_the_test_list_and_a_contact_not_on_the_deal(self):
        from actions.adhoc_probe.runner import ProbeRefused
        with self.assertRaises(ProbeRefused):
            self.probe("list", deal="9999")
        with self.assertRaises(ProbeRefused):
            self.probe("contact-patch", contact_id="nope", confirm=True)
        self.assertEqual(self.hub.calls, [])

    def test_without_confirm_nothing_is_sent(self):
        self.probe("contact-patch", HS_DAD)
        self.probe("label-move", HS_DAD)
        self.assertEqual(self.hub.calls, [])

    def test_contact_patch_and_label_move_are_read_back(self):
        out = self.probe("contact-patch", HS_DAD, confirm=True)
        self.assertEqual(self.hub.calls, [("patch", HS_DAD, {"work_number": "+442079460000"})])
        self.assertTrue(out["readBackMatches"])
        out = self.probe("label-move", HS_DAD, confirm=True)
        self.assertEqual(self.hub.calls, [("remove", HS_MUM), ("add", HS_DAD)])
        self.assertEqual((out["labelOnlyOnTarget"], out["otherLabelsKept"]), (True, True))
        self.assertNotIn("7700", Path(out["report"]).read_text())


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
