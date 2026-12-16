"""registry-remove, the refresh leaving out excluded and test children, and registry-send. Fakes only; temp registry."""

import argparse
import contextlib
import io
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import requests

from actions.adhoc_requests.reads import IncompleteRead
from actions.registry import cli_remove, cli_send, lookup, refresh, send, store, test_children
from tests.test_registry import Base, FakeHubSpot, child

SECRET = "s" * 40
ENV = {"REGISTRY_SEND_MODE": "live", "REGISTRY_SEND_URL": "https://dash.example/registry", "REGISTRY_SEND_SECRET": SECRET}
TABLES = ("children", "child_urns", "child_deals", "child_emails", "same_child_decisions")


def fill(cid, deal, urn):
    store.upsert_child(cid, f"Testchild {cid}", "2024-01-02", "HDCW", "test")
    store.add_urn(cid, urn)
    store.add_deal(cid, deal, store.OPERATIONS)
    store.add_email(cid, "parent@example.com")
    store.set_decision(deal, cid, store.SAME)


class RemoveTests(Base):
    def rows(self, cid):
        with contextlib.closing(sqlite3.connect(store.store_path())) as c:
            return [c.execute(f"SELECT COUNT(*) FROM {t} WHERE famly_child_id = ?", (cid,)).fetchone()[0] for t in TABLES]

    def test_removes_only_that_child_everywhere_and_keeps_it_out(self):
        fill("c1", "101", "HD0001CW")
        fill("c2", "102", "HD0002CW")
        fill("c3", "103", "HD0003CW")
        store.add_sibling("c1", "c2", "101")
        store.add_sibling("c2", "c3", "102")
        store.remove_child("c1", store.REQUESTED)
        self.assertEqual(self.rows("c1"), [0] * 5)
        self.assertEqual((self.rows("c2"), self.rows("c3")), ([1] * 5, [1] * 5))
        self.assertEqual(store.siblings("c2"), ["c3"])
        # no add of any kind brings it back, including the workers' own
        self.assertFalse(store.upsert_child("c1", "x", "2024-01-02", "HDCW", "t"))
        self.assertEqual(store.add_email("c1", "a@example.com"), store.EXCLUDED)
        self.assertEqual(store.add_sibling("c3", "c1", "9"), store.EXCLUDED)
        store.set_decision("101", "c1", store.SAME)
        self.assertEqual(lookup.record_new_child("c1", "x", "2024-01-02", "HDCW", "HD0009CW", "101"), store.EXCLUDED)
        self.assertEqual(lookup.record_existing_child("c1", {"name": "x"}, "HDCW", "101"), store.EXCLUDED)
        self.assertEqual(self.rows("c1"), [0] * 5)
        self.assertTrue(store.allow_child("c1"))
        self.assertTrue(store.upsert_child("c1", "x", "2024-01-02", "HDCW", "t"))

    def test_a_failed_removal_changes_nothing(self):
        fill("c1", "101", "HD0001CW")
        with store._open() as c:
            c.execute("CREATE TRIGGER stop BEFORE DELETE ON child_emails BEGIN SELECT RAISE(ABORT, 'no'); END")
        with self.assertRaises(sqlite3.Error):
            store.remove_child("c1", store.REQUESTED)
        self.assertEqual(self.rows("c1"), [1] * 5)
        self.assertEqual(store.excluded_ids(), set())

    def cli(self, *ids, confirm=False, allow=False):
        args = argparse.Namespace(child_id=list(ids), reason="requested", allow_again=allow, confirm=confirm)
        with contextlib.redirect_stderr(io.StringIO()), mock.patch.object(cli_remove, "configure_logging"), \
                mock.patch.object(refresh, "REPORTS_DIR", self.tmp.name):
            return cli_remove.handle(args)

    def test_the_command_lists_first_and_a_mistyped_id_stops_everything(self):
        fill("c1", "101", "HD0001CW")
        report = Path(self.tmp.name) / "registry_refresh_2026-12-15.csv"
        report.write_text("code,famly_child_id,deal_id,child_name,issue\nx,c1,,Name One,\nx,,101,Name One,\nx,c2,,Two,\n")
        self.assertEqual(self.cli("c1")["mode"], "list")
        self.assertIn("Name One", report.read_text())
        self.assertEqual(self.rows("c1"), [1] * 5)
        with self.assertRaises(SystemExit):
            self.cli("c1", "typo", confirm=True)
        self.assertEqual(self.rows("c1"), [1] * 5)
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.NOTSET)                     # another test module may have switched logging off
        logging.getLogger("actions.registry.cli_remove").disabled = False
        with self.assertLogs("actions.registry.cli_remove", "INFO") as logs:
            self.cli("c1", confirm=True)
        self.assertNotIn("Testchild", str(logs.output))
        self.assertEqual(self.rows("c1"), [0] * 5)
        self.assertNotIn("Name One", report.read_text())
        self.assertIn("Two", report.read_text())
        self.cli("c1", confirm=True, allow=True)
        self.assertEqual(store.excluded_ids(), set())


class RefreshTests(Base):
    def run_refresh(self, kids, deals=(), tests=(), dry_run=False):
        self.posts = []
        d = Path(self.tmp.name)
        read = tests if callable(tests) else lambda: set(tests)
        return refresh.run(FakeHubSpot(list(deals)), None, dry_run=dry_run, post=lambda t: self.posts.append(t) or True,
                           state_file=d / "state.json", reports_dir=d / "reports", children={c.id: c for c in kids},
                           site_codes={"inst-cw": "HDCW"}, read_test_ids=read)

    def test_excluded_and_test_children_go_with_their_deals_and_raise_no_issue(self):
        for i in ("md", "t1", "gone"):
            store.upsert_child(i, i, "2024-01-02", "HDCW", "t")
        store.add_deal("t1", "201", store.ADHOC)
        store.remove_child("md", store.REQUESTED)
        kids = [child("c1", urn="HD0001CW"), child("md", urn="HD0002CW"), child("t1", refs=["201"], urn="HD0003CW")]
        deals = [{"id": "101", "dealstage": "ops", "child_urn": "HD0001CW"},
                 {"id": "102", "dealstage": "ops", "child_urn": "HD0002CW"},
                 {"id": "201", "dealstage": "adhoc", "famly_childid": "t1"}]
        # a dry run changes nothing
        self.assertEqual(self.run_refresh(kids, deals, ["t1"], dry_run=True)["removed"], 1)
        self.assertIsNotNone(store.by_child_id("t1"))
        self.assertFalse(refresh.last_path().exists())

        result = self.run_refresh(kids, deals, ["t1"])
        self.assertEqual(set(store.child_ids_by_site()), {"c1", "gone"})
        self.assertIsNone(store.by_deal("201"))
        self.assertEqual(store.by_deal("101").famly_child_id, "c1")
        self.assertEqual((result["openIssues"], result["liveDealsWithoutChild"]), (1, 0))       # only `gone`
        self.assertEqual(json.loads(refresh.last_path().read_text())["gone"], ["gone"])
        # the flag taken off in Famly: the child is held again
        self.run_refresh(kids, deals)
        self.assertEqual(store.by_deal("201").famly_child_id, "t1")
        self.assertIsNone(store.by_child_id("md"))

    def test_an_excluded_child_deleted_in_famly_raises_no_issue_for_its_deal(self):
        fill("old", "101", "HD0001CW")
        store.remove_child("old", store.DELETED)
        result = self.run_refresh([child("c1")], [{"id": "101", "dealstage": "ops", "famly_childid": "old"}])
        self.assertEqual(result["openIssues"], 0)

    def test_a_deal_on_an_unheld_and_a_held_child_is_reported_and_not_linked(self):
        store.remove_child("old", store.DELETED)
        kids = [child("kept", urn="HD0001CW"), child("t1", urn="HD0002CW")]
        self.run_refresh(kids, [
            {"id": "101", "dealstage": "ops", "famly_childid": "old", "child_urn": "HD0001CW"},
            {"id": "102", "dealstage": "ops", "famly_childid": "t1", "child_urn": "HD0001CW"}], ["t1"])
        self.assertEqual(store.by_child_id("kept").deals, [])
        self.assertIn("deal 101", self.posts[0])
        self.assertIn("deal 102", self.posts[0])

    def test_a_test_childs_urn_and_deal_move_to_the_real_child_the_same_night(self):
        fill("t1", "101", "HD0001CW")
        result = self.run_refresh([child("real", urn="HD0001CW"), child("t1")],
                                  [{"id": "101", "dealstage": "ops", "child_urn": "HD0001CW"}], ["t1"])
        self.assertEqual((store.by_deal("101").famly_child_id, result["openIssues"]), ("real", 0))

    def test_a_failed_flag_read_or_too_many_flags_stops_before_any_change(self):
        store.upsert_child("t1", "x", "2024-01-02", "HDCW", "t")

        def broken():
            raise TimeoutError()
        kids = [child("c1"), child("t1")]
        many = ["t1"] + [f"x{i}" for i in range(refresh.MAX_TEST_CHILDREN)]
        for tests, code in ((broken, "read_failed_TimeoutError"), (many, "too_many_test_children")):
            with self.assertRaises(refresh.RefreshAborted) as caught:
                self.run_refresh(kids, tests=tests)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(set(store.child_ids_by_site()), {"t1"})

    def test_the_flag_read_follows_pages_and_refuses_an_odd_answer(self):
        def gql(*pages):
            return mock.Mock(execute=mock.Mock(side_effect=[
                {"data": {"childrenList": {"children": kids, "next": nxt}}} for kids, nxt in pages]))
        good = gql(([{"id": "a", "isTestChild": True}], "n"), ([{"id": "b", "isTestChild": False}], None))
        self.assertEqual(test_children.read(good, [("CW", "i")]), {"a"})
        for bad in (gql(([{"id": "a", "isTestChild": None}], None)), gql(([], "n"), ([], "n")), gql(([], None))):
            with self.assertRaises(IncompleteRead):
                test_children.read(bad, [("CW", "i")])


class Answer:
    def __init__(self, status=200, body=None):
        self.status_code, self.body = status, body

    def json(self):
        if self.body is None:
            raise ValueError("no json")
        return self.body


class SendTests(Base):
    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, ENV)
        patch.start()
        self.addCleanup(patch.stop)
        fill("c1", "101", "HD0001CW")
        store.upsert_child("c2", "Testchild Two", "2024-01-02", None, "t")
        fill("gone", "109", "HD0009CW")
        refresh.save_last({"gone"})

    def send(self, *answers):
        self.calls = []

        def post(url, **kw):
            self.calls.append((url, kw))
            answer = answers[len(self.calls) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return send.send(send.build(), post=post, sleep=lambda s: None)

    def test_the_payload_holds_ids_and_codes_only_and_is_signed(self):
        self.send(Answer(body={"children": 2}))
        url, kw = self.calls[0]
        body = json.loads(kw["data"])
        self.assertEqual(set(body), {"version", "generatedAt", "refreshedAt", "count", "children"})
        self.assertEqual(body["children"], [
            {"famlyChildId": "c1", "site": "HDCW", "deals": [{"dealId": "101", "kind": "operations"}]},
            {"famlyChildId": "c2", "site": None, "deals": []}])
        for private in (b"Testchild", b"2024-01-02", b"hd0001cw", b"parent@"):
            self.assertNotIn(private, kw["data"])
        stamp = kw["headers"]["X-Registry-Timestamp"]
        self.assertEqual(kw["headers"]["X-Registry-Signature"], send.sign(SECRET, stamp, kw["data"]))
        self.assertIs(kw["allow_redirects"], False)

    def test_tries_again_only_when_it_may_help(self):
        self.assertEqual(self.send(requests.Timeout(), Answer(503), Answer(body={"children": 2})), 3)
        for answer, code in ((Answer(401), "http_401"), (Answer(302), "http_302"), (Answer(200), "answer_not_understood"),
                             (Answer(body={"children": 1}), "count_differs")):
            with self.assertRaises(send.SendRefused) as caught:
                self.send(answer)
            self.assertEqual((caught.exception.code, len(self.calls)), (code, 1))

    def test_refuses_a_stale_missing_or_empty_list_and_bad_settings(self):
        def code(call):
            with self.assertRaises(send.SendRefused) as caught:
                call()
            return caught.exception.code
        self.assertEqual(code(lambda: send.build(datetime.now(timezone.utc) + timedelta(hours=37))), "refresh_too_old")
        refresh.save_last({"gone", "c1", "c2"})
        self.assertEqual(code(send.build), "empty_registry")
        refresh.last_path().unlink()
        self.assertEqual(code(send.build), "no_refresh_record")
        for key, value, want in (("REGISTRY_SEND_URL", "http://dash.example/x", "url_not_https"),
                                 ("REGISTRY_SEND_SECRET", "short", "secret_missing_or_short")):
            with mock.patch.dict(os.environ, {key: value}):
                self.assertEqual(code(send.settings), want)

    def test_the_command_sends_only_with_confirm_and_live_and_says_when_it_failed(self):
        with mock.patch.object(send, "send", side_effect=send.SendRefused("http_500")) as sender, \
                mock.patch("integrations.slack.post_notice") as slack, \
                mock.patch("core.logging_setup.configure_logging"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli_send.handle(argparse.Namespace(confirm=False))["withoutDeal"], 1)
            with mock.patch.dict(os.environ, {"REGISTRY_SEND_MODE": "off"}), self.assertRaises(SystemExit):
                cli_send.handle(argparse.Namespace(confirm=True))
            sender.assert_not_called()
            slack.assert_not_called()
            with self.assertRaises(SystemExit):
                cli_send.handle(argparse.Namespace(confirm=True))
            self.assertIn("http_500", slack.call_args[0][0])
