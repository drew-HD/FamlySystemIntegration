"""famly-sync-backfill: child selection (active, not Ad Hoc Only, never guessed), dry sends nothing, --confirm patches
through the live sync's functions, the Bill Payer label never moves, no Slack, the live flag store untouched,
the CSV carries codes and property names only, the sync lock is respected."""

import csv
import fcntl
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions.famly_webhook import backfill, child_sync
from actions.onboard_audit.runner import FamlyChild
from actions.onboard_dry_run.bill_payers import Payer
from tests.test_famly_sync_contact import (BP, CHILD, DAD, HS_DAD, HS_MUM, MUM, OPS, PRIMARY, FakeGql, FakeHub,
                                           contact_node, hs_props)

TODAY = "2026-12-03"
SITE = "site-1"


class Hub(FakeHub):
    def get_deal(self, deal_id, extra_properties=()):
        if deal_id in self.deals:
            return dict(self.deals[deal_id])
        return {"dealstage": "s_ops", "famly_childid": CHILD, "location_of_interest": "City",
                "child_first_name": "Alice", "child_last_name": "Smyth"}

    def write_child_details(self, deal_id, props):
        self.calls.append(("child", deal_id, props))


class Rest:
    def __init__(self, child_tags=None, fail=False):
        self.child_tags, self.fail, self.paths = child_tags or {}, fail, []

    def get(self, path, params=None):
        self.paths.append(path)
        if self.fail:
            raise RuntimeError("down")
        if path == "/v2/tags":
            return [{"tagId": "t-adhoc", "title": "Ad Hoc Only", "institutionId": params["institutionId"]},
                    {"tagId": "t-old", "title": "Ad Hoc Only", "institutionId": params["institutionId"],
                     "deletedAt": "2025-01-01"}]
        child_id = path.split("/")[3]
        return {"tags": [{"tagId": t} for t in self.child_tags.get(child_id, [])]}


def famly_child(cid, first="2025-01-01", last="", contacts=(MUM, DAD)):
    child = FamlyChild(id=cid, full_name="Alice Smith")
    child.relations = [(SITE, first, last)]
    child.contacts = [mock.Mock(id=c) for c in contacts]
    return child


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = self.tmp / "famly_sync.sqlite3"
        self.blanks = {"child": self.tmp / "cb.csv", "contact": self.tmp / "kb.csv"}
        self.payers = [Payer(id="bp1", email="mum@example.com", children={CHILD: 1.0})]
        for p in (mock.patch("actions.onboard_dry_run.derive.site_for_location", return_value=("city", SITE)),
                  mock.patch.dict(os.environ, {"FAMLY_SYNC_BILL_PAYER": "on"}),
                  mock.patch("integrations.slack.post_notice", side_effect=AssertionError("no Slack"))):
            p.start()
            self.addCleanup(p.stop)

    def run_backfill(self, confirm=False, children=None, rest=None, mum_phone="+447700900999"):
        famly = [contact_node(MUM, "Jane", "Smith", "mum@example.com"),
                 contact_node(DAD, "John", "Smith", "dad@example.com", relation="Father", phones=(), address=None)]
        hub = {HS_MUM: hs_props("Jane", "Smith", "mum@example.com", phone=mum_phone),
               HS_DAD: hs_props("John", "Smith", "dad@example.com", phone="", mobilephone="", address="",
                                zip="", city="")}
        self.hub = Hub(hub, {HS_MUM: [PRIMARY], HS_DAD: [PRIMARY, BP]})   # the label is on the wrong parent
        out = backfill.run(confirm=confirm, gql=FakeGql(famly), hubspot=self.hub, rest=rest or Rest(),
                           registry_deals=lambda c: [], scan_payers=lambda site: list(self.payers),
                           children=children or {CHILD: famly_child(CHILD)}, store_path=self.store,
                           out_dir=self.tmp, today=TODAY, blanks=self.blanks)
        rows = list(csv.DictReader(open(out["csv"]))) if out.get("csv") else []
        return out, rows


class SelectionTests(Base):
    def test_only_active_children_without_the_ad_hoc_tag_and_unreadable_tags_are_errors(self):
        kids = {"a": famly_child("a"), "left": famly_child("left", last="2026-11-30"),
                "future": famly_child("future", first="2027-01-05"), "adhoc": famly_child("adhoc"),
                "ends_today": famly_child("ends_today", last=TODAY)}
        chosen, errors = backfill.select(kids, backfill.AdhocTags(Rest({"adhoc": ["t-adhoc"], "a": ["t-old"]})),
                                         TODAY)
        self.assertEqual(sorted(c.id for c in chosen), ["a", "ends_today"])
        self.assertEqual(errors, [])
        chosen, errors = backfill.select({"a": famly_child("a")}, backfill.AdhocTags(Rest(fail=True)), TODAY)
        self.assertEqual((chosen, [e["note"] for e in errors]), ([], ["adhoc_tag_read_failed"]))
        rest = Rest()
        rest.get = lambda path, params=None: Rest().get(path, params) if path == "/v2/tags" else {}
        chosen, errors = backfill.select({"a": famly_child("a")}, backfill.AdhocTags(rest), TODAY)
        self.assertEqual((chosen, [e["note"] for e in errors]), ([], ["adhoc_tag_read_failed"]))


class RunTests(Base):
    def test_dry_sends_nothing_and_lists_would_patch_and_the_label(self):
        out, rows = self.run_backfill()
        self.assertEqual(self.hub.calls, [])
        self.assertIn("_dryrun_", out["csv"])
        got = {(r["kind"], r["contact_id"]): (r["status"], r["note"]) for r in rows}
        self.assertEqual(got[("child", "")], ("would_patch", "child_last_name"))
        self.assertEqual(got[("contact", MUM)], ("would_patch", "phone"))
        self.assertEqual(got[("bill_payer", "")], ("skipped", "label_not_moved"))
        self.assertNotIn(("contact", DAD), got)          # no change: not listed
        self.assertEqual({r["deal_id"] for r in rows}, {OPS})

    def test_confirm_patches_once_each_and_never_moves_the_label(self):
        out, rows = self.run_backfill(confirm=True)
        self.assertNotIn("_dryrun_", out["csv"])
        kinds = [c[0] for c in self.hub.calls]
        self.assertEqual(sorted(kinds), ["child", "patch"])         # no remove / add
        self.assertEqual(self.hub.calls[0], ("child", OPS, {"child_last_name": "Smith"}))
        got = {(r["kind"], r["contact_id"]): (r["status"], r["note"]) for r in rows}
        self.assertEqual(got[("contact", MUM)], ("done", "patched:phone"))
        self.assertEqual(got[("bill_payer", "")], ("skipped", "label_not_moved"))

    def test_csv_has_no_values_and_the_live_flag_store_is_untouched(self):
        self.payers.append(Payer(id="bp2", email="dad@example.com", children={CHILD: 1.0}))
        out, rows = self.run_backfill(confirm=True)
        text = open(out["csv"]).read()
        for value in ("mum@example.com", "dad@example.com", "07700", "+44", "High St", "Smyth", "Jane"):
            self.assertNotIn(value, text)
        self.assertIn(("flag", "several_famly_payers"),
                      [(r["status"], r["note"]) for r in rows if r["kind"] == "bill_payer"])
        if self.store.exists():
            with sqlite3.connect(self.store) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
                if "famly_flags" in tables:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM famly_flags").fetchone()[0], 0)

    def test_ad_hoc_child_is_not_synced(self):
        out, rows = self.run_backfill(confirm=True, rest=Rest({CHILD: ["t-adhoc"]}))
        self.assertEqual((self.hub.calls, rows, out["children"]), ([], [], 0))

    def test_lock_held_does_nothing(self):
        lock_path = self.store.with_name(child_sync.LOCK_NAME)
        with open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            out, rows = self.run_backfill(confirm=True)
        self.assertEqual(out, {"mode": "live", "locked": True})
        self.assertEqual(self.hub.calls, [])


if __name__ == "__main__":
    unittest.main()
