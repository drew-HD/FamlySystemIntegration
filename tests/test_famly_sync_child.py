"""Famly -> HubSpot child sync: deal lookup (refs then registry, never guess), field diff, blanks, modes, writer."""

import csv
import logging
import tempfile
import unittest
from pathlib import Path

from actions.famly_webhook import child_sync, store
from core.hubspot import HubSpotDealWriter, HubSpotError

CHILD = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-2222-3333-4444-555555555555"
OPS, ADHOC, OPS2 = "5001", "5002", "5003"
STAGES = {"s_ops": ("Operations", "Enrolled"), "s_adhoc": ("Ad Hoc", "Approved")}


def node(**over):
    base = {"id": CHILD, "externalId": "HD0001CL", "birthday": "2023-04-05",
            "name": {"firstName": "Alice", "lastName": "Smith"},
            "externalSystemsReferences": [{"system": "HUBSPOT", "foreignId": OPS},
                                          {"system": "HUBSPOT", "foreignId": ADHOC}]}
    base.update(over)
    return base


class FakeGql:
    def __init__(self, row=None, error=None):
        self.row, self.error, self.calls = row, error, 0

    def execute(self, query_path, variables, operation_name):
        self.calls += 1
        if self.error:
            raise self.error
        assert variables == {"childIds": [CHILD]}
        return {"data": {"children": {"listByChildIds": {"result": [self.row] if self.row else []}}}}


class FakeHub:
    def __init__(self, deals, fail=False):
        self.deals, self.fail, self.writes = deals, fail, []

    def stage_names(self):
        return STAGES

    def get_deal(self, deal_id, extra_properties=()):
        assert {"child_first_name", "child_urn", "famly_childid"} <= set(extra_properties)
        if deal_id not in self.deals:
            raise HubSpotError("not found", status_code=404)
        return dict(self.deals[deal_id])

    def write_child_details(self, deal_id, props):
        self.writes.append((deal_id, props))
        if self.fail:
            raise HubSpotError("boom", status_code=500)


def ops_deal(**over):
    base = {"dealstage": "s_ops", "famly_childid": CHILD, "child_first_name": "Alice", "child_last_name": "Smith",
            "child_date_of_birth": "2023-04-05", "child_urn": "HD0001CL"}
    base.update(over)
    return base


class SyncChildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "sync.sqlite3"
        self.blanks = self.tmp / "blanks.csv"
        self.posts = []

    def sync(self, row, deals, mode="live", registry=(), fail=False):
        self.hub = FakeHub(deals, fail=fail)
        return child_sync.sync_child(CHILD, mode, FakeGql(row), self.hub, lambda c: list(registry),
                                     self.posts.append, self.blanks)

    def test_equal_values_send_nothing(self):
        deals = {OPS: ops_deal(child_date_of_birth="1680652800000", child_urn="hd0001cl"),
                 ADHOC: {"dealstage": "s_adhoc"}}
        self.assertEqual(self.sync(node(), deals), (store.DONE, "no_change"))
        self.assertEqual(self.hub.writes, [])

    def test_only_differing_fields_patched_on_the_operations_deal_never_adhoc(self):
        deals = {OPS: ops_deal(child_first_name="Alicia", child_urn="HD0009CL"),
                 ADHOC: {"dealstage": "s_adhoc", "child_first_name": "X"}}
        status, note = self.sync(node(), deals)
        self.assertEqual(status, store.DONE)
        self.assertEqual(self.hub.writes, [(OPS, {"child_first_name": "Alice", "child_urn": "HD0001CL"})])
        self.assertEqual(note, "patched:child_first_name,child_urn")
        self.assertEqual(self.posts, [])                       # no DOB change, no Slack

    def test_dob_change_patches_and_flags_without_the_date(self):
        status, _ = self.sync(node(), {OPS: ops_deal(child_date_of_birth="2023-04-06")})
        self.assertEqual(self.hub.writes, [(OPS, {"child_date_of_birth": "2023-04-05"})])
        self.assertEqual(len(self.posts), 1)
        self.assertIn("Alice Smith", self.posts[0])
        self.assertIn(OPS, self.posts[0])
        self.assertNotIn("2023", self.posts[0])

    def test_blank_in_famly_is_skipped_and_listed_never_cleared(self):
        row = node(externalId="", name={"firstName": "Alice", "lastName": ""})
        status, note = self.sync(row, {OPS: ops_deal()})
        self.assertEqual((status, self.hub.writes), (store.DONE, []))
        self.assertIn("blank:child_last_name,child_urn", note)
        self.sync(row, {OPS: ops_deal()})                       # listed once only
        rows = list(csv.DictReader(self.blanks.read_text().splitlines()))
        self.assertEqual(sorted(r["property"] for r in rows), ["child_last_name", "child_urn"])
        self.assertEqual({r["child_id"] for r in rows} | {r["deal_id"] for r in rows}, {CHILD, OPS})
        self.assertNotIn("Alice", self.blanks.read_text())

    def test_dry_mode_never_patches_or_posts(self):
        status, note = self.sync(node(), {OPS: ops_deal(child_date_of_birth="2020-01-01")}, mode="dry")
        self.assertEqual((status, note, self.hub.writes, self.posts),
                         (store.DRY_CHECKED, "dry:child_date_of_birth", [], []))

    def test_registry_fallback_when_no_operations_reference(self):
        row = node(externalSystemsReferences=[{"system": "HUBSPOT", "foreignId": ADHOC}])
        deals = {OPS: ops_deal(child_last_name="Smyth"), ADHOC: {"dealstage": "s_adhoc"}}
        self.sync(row, deals, registry=[OPS])
        self.assertEqual(self.hub.writes, [(OPS, {"child_last_name": "Smith"})])

    def test_never_guesses(self):
        cases = [
            (node(externalSystemsReferences=[]), {OPS: ops_deal()}, [], "no_operations_deal"),
            (node(externalSystemsReferences=[]), {OPS: ops_deal(), OPS2: ops_deal()}, [OPS, OPS2],
             "several_operations_deals"),
            (node(externalSystemsReferences=[{"system": "HUBSPOT", "foreignId": OPS},
                                             {"system": "HUBSPOT", "foreignId": OPS2}]),
             {OPS: ops_deal(), OPS2: ops_deal()}, [], "several_operations_deals"),
            (node(), {OPS: ops_deal(famly_childid=OTHER)}, [], "deal_points_at_another_child"),
            (node(), {OPS: ops_deal(), OPS2: ops_deal()}, [OPS2], "registry_names_another_deal"),
            (node(), {OPS: ops_deal(), OPS2: ops_deal()}, [OPS, OPS2], "several_operations_deals"),
            (node(externalSystemsReferences=[]), {ADHOC: {"dealstage": "s_adhoc"}}, [ADHOC],
             "registry_deal_not_operations"),
        ]
        for row, deals, registry, code in cases:
            with self.subTest(code=code):
                self.assertEqual(self.sync(row, deals, registry=registry), (store.SKIPPED, code))
                self.assertEqual(self.hub.writes, [])

    def test_patch_failure_is_one_attempt_and_failed(self):
        status, note = self.sync(node(), {OPS: ops_deal(child_first_name="Al")}, fail=True)
        self.assertEqual((status, note), (store.FAILED, "patch_failed:child_first_name"))
        self.assertEqual(len(self.hub.writes), 1)

    def test_run_groups_child_events_leaves_contacts_and_logs_no_values(self):
        for eid, obj in (("e1", "Child"), ("e2", "Child"), ("e3", "Contact")):
            store.enqueue(eid, "hdcity", obj, "Updated", CHILD, None, path=self.db)
        hub = FakeHub({OPS: ops_deal(child_first_name="Al")})
        gql = FakeGql(node())
        with self.assertLogs("actions.famly_webhook.child_sync", logging.INFO) as logs:
            out = child_sync.run(mode="live", gql=gql, hubspot=hub, registry_deals=lambda c: [], post=self.posts.append,
                                 store_path=self.db, blanks_path=self.blanks)
        self.assertEqual((out["children"], out[store.DONE], gql.calls, len(hub.writes)), (1, 1, 1, 1))
        joined = "\n".join(logs.output)
        for value in ("Alice", "Smith", "2023-04-05", "HD0001CL"):
            self.assertNotIn(value, joined)
        with store.connect(self.db) as conn:
            status = {r["event_id"]: (r["status"], r["note"]) for r in conn.execute("SELECT * FROM famly_events")}
        self.assertEqual(status["e1"], (store.DONE, "patched:child_first_name"))
        self.assertEqual(status["e2"], status["e1"])
        self.assertEqual(status["e3"][0], store.QUEUED)         # contacts are the next branch's
        self.assertEqual(child_sync.run(mode="off", store_path=self.db), {"mode": "off", "children": 0})

    def test_famly_event_names_with_the_event_suffix_are_picked_up(self):
        # Seen live 2026-12-03: Famly sends objectType ChildEvent / ContactEvent; nothing was drained.
        for eid, obj in (("c1", "ChildEvent"), ("c2", "Child"), ("k1", "ContactEvent"), ("b1", "BillpayerEvent"),
                         ("x1", "ChildEventual")):
            store.enqueue(eid, "hdwest", obj, "Updated", CHILD, "k" if obj.startswith("Contact") else None,
                          path=self.db)
        self.assertEqual({e["event_id"] for e in store.queued_events("Child", path=self.db)}, {"c1", "c2"})
        self.assertEqual({e["event_id"] for e in store.queued_events("Contact", path=self.db)}, {"k1"})
        out = child_sync.run(mode="live", gql=FakeGql(node()), hubspot=FakeHub({OPS: ops_deal(child_first_name="Al")}),
                             registry_deals=lambda c: [], post=self.posts.append, store_path=self.db,
                             blanks_path=self.blanks)
        self.assertEqual((out["children"], out[store.DONE]), (1, 1))

    def test_store_from_the_intake_branch_gains_the_note_column(self):
        import sqlite3
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE famly_events (event_id TEXT PRIMARY KEY, site TEXT NOT NULL, object_type TEXT,"
                     " operation TEXT, child_id TEXT, contact_id TEXT, status TEXT NOT NULL, received_at TEXT NOT NULL,"
                     " updated_at TEXT NOT NULL)")
        conn.execute("INSERT INTO famly_events VALUES ('old','hdcity','Child','Updated',?,NULL,'queued','t','t')", (CHILD,))
        conn.commit()
        conn.close()
        self.assertEqual([e["event_id"] for e in store.queued_events("child", path=self.db)], ["old"])
        store.finish(["old"], store.SKIPPED, "no_operations_deal", path=self.db)
        self.assertEqual(store.queued_events("Child", path=self.db), [])

    def test_a_second_run_while_one_holds_the_lock_does_nothing(self):
        import fcntl
        store.enqueue("e1", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        with open(self.db.with_name(child_sync.LOCK_NAME), "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            out = child_sync.run(mode="live", gql=FakeGql(node()), hubspot=FakeHub({}), store_path=self.db)
        self.assertTrue(out["locked"])
        self.assertEqual(len(store.queued_events("Child", path=self.db)), 1)


class DryRunQueueTests(unittest.TestCase):
    """Drew 2026-12-03: a dry run that would patch leaves the events queued for the first live run."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "sync.sqlite3"
        self.posts = []

    def run_sync(self, mode, deals, gql=None):
        self.hub = FakeHub(deals)
        self.gql = gql or FakeGql(node())
        return child_sync.run(mode=mode, gql=self.gql, hubspot=self.hub, registry_deals=lambda c: [],
                              post=self.posts.append, store_path=self.db, blanks_path=self.tmp / "blanks.csv")

    def rows(self):
        with store.connect(self.db) as conn:
            return {r["event_id"]: (r["status"], r["note"]) for r in conn.execute("SELECT * FROM famly_events")}

    def test_dry_would_patch_stays_queued_with_note_and_sends_nothing(self):
        store.enqueue("e1", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        out = self.run_sync("dry", {OPS: ops_deal(child_first_name="Al")})
        self.assertEqual(out[store.DRY_CHECKED], 1)
        self.assertEqual(self.rows()["e1"], (store.QUEUED, "dry:child_first_name"))
        self.assertEqual((self.hub.writes, self.posts), ([], []))
        self.assertEqual(store.dry_checked_count(self.db), 1)

    def test_second_dry_run_does_not_reread_a_checked_child(self):
        store.enqueue("e1", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        self.run_sync("dry", {OPS: ops_deal(child_first_name="Al")})
        out = self.run_sync("dry", {OPS: ops_deal(child_first_name="Al")})
        self.assertEqual((out["children"], self.gql.calls), (0, 0))
        self.assertEqual(self.rows()["e1"][0], store.QUEUED)

    def test_new_event_for_the_same_child_is_checked_again_in_dry(self):
        store.enqueue("e1", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        self.run_sync("dry", {OPS: ops_deal(child_first_name="Al")})
        store.enqueue("e2", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        out = self.run_sync("dry", {OPS: ops_deal(child_first_name="Al")})
        self.assertEqual((out["children"], self.gql.calls, len(self.hub.writes)), (1, 1, 0))
        self.assertEqual({k: v[0] for k, v in self.rows().items()}, {"e1": store.QUEUED, "e2": store.QUEUED})

    def test_live_after_dry_patches_once_and_finishes_every_event(self):
        store.enqueue("e1", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        self.run_sync("dry", {OPS: ops_deal(child_first_name="Al")})
        store.enqueue("e2", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        out = self.run_sync("live", {OPS: ops_deal(child_first_name="Al")})
        self.assertEqual((out["children"], out[store.DONE], self.gql.calls), (1, 1, 1))
        self.assertEqual(self.hub.writes, [(OPS, {"child_first_name": "Alice"})])
        self.assertEqual(self.rows(), {"e1": (store.DONE, "patched:child_first_name"),
                                       "e2": (store.DONE, "patched:child_first_name")})
        self.assertEqual(store.dry_checked_count(self.db), 0)
        again = self.run_sync("live", {OPS: ops_deal(child_first_name="Al")})
        self.assertEqual((again["children"], len(self.hub.writes)), (0, 0))

    def test_checked_event_waits_for_live_when_a_later_dry_result_is_no_change(self):
        store.enqueue("e1", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        self.run_sync("dry", {OPS: ops_deal(child_first_name="Al")})
        store.enqueue("e2", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        self.run_sync("dry", {OPS: ops_deal()})
        self.assertEqual(self.rows(), {"e1": (store.QUEUED, "dry:child_first_name"), "e2": (store.DONE, "no_change")})
        out = self.run_sync("live", {OPS: ops_deal()})
        self.assertEqual((out["children"], len(self.hub.writes), self.rows()["e1"]), (1, 0, (store.DONE, "no_change")))

    def test_dry_no_change_skip_and_failure_finish_as_in_live(self):
        store.enqueue("e1", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        self.run_sync("dry", {OPS: ops_deal()})
        self.assertEqual(self.rows()["e1"], (store.DONE, "no_change"))
        store.enqueue("e2", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        self.run_sync("dry", {}, gql=FakeGql(node(externalSystemsReferences=[])))
        self.assertEqual(self.rows()["e2"][0], store.SKIPPED)
        store.enqueue("e3", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        self.run_sync("dry", {}, gql=FakeGql(error=RuntimeError("down")))
        self.assertEqual(self.rows()["e3"], (store.FAILED, "famly_read_failed"))

    def test_store_guards_dry_notes_and_status_command_counts_them(self):
        from actions.famly_webhook import cli_status
        store.enqueue("e1", "hdcity", "Child", "Updated", CHILD, None, path=self.db)
        with self.assertRaises(ValueError):
            store.mark_dry_checked(["e1"], "patched:x", path=self.db)
        with self.assertRaises(ValueError):
            store.finish(["e1"], store.DRY_CHECKED, "dry:x", path=self.db)
        store.mark_dry_checked(["e1"], "dry:child_urn", path=self.db)
        self.assertEqual(store.queued_events("Child", path=self.db, unchecked_only=True), [])
        self.assertEqual(len(store.queued_events("Child", path=self.db)), 1)
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"FAMLY_SYNC_STORE_PATH": str(self.db)}):
            self.assertEqual(cli_status.handle(None)["dryChecked"], 1)


class WriterTests(unittest.TestCase):
    def test_write_child_details_guards_and_sends_once(self):
        class Resp:
            def __init__(self, status): self.status_code, self.headers = status, {}
            def json(self): return {}

        class Session:
            def __init__(self): self.sent = []
            def patch(self, url, headers=None, json=None, timeout=None):
                self.sent.append((url, json))
                return Resp(500)

        session = Session()
        writer = HubSpotDealWriter("tok", session=session, sleep=lambda s: None)
        for bad in ({}, {"dealname": "x"}, {"child_first_name": " "}, {"child_date_of_birth": "05/04/2023"},
                    {"famly_sync_status": "x"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                writer.write_child_details("5001", bad)
        self.assertEqual(session.sent, [])
        with self.assertRaises(HubSpotError):
            writer.write_child_details("5001", {"child_first_name": "Alice", "child_date_of_birth": "2023-04-05"})
        self.assertEqual(len(session.sent), 1)                  # a 500 is never retried
        self.assertEqual(session.sent[0][1], {"properties": {"child_first_name": "Alice",
                                                             "child_date_of_birth": "2023-04-05"}})


if __name__ == "__main__":
    unittest.main()
