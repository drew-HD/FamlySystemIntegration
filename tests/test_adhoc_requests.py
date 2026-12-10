import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from actions.adhoc_requests import reads, runner, store

SITES = [("Westminster", "inst-w")]


def purchase(pid, *, approved=False, rejected=False, child="Nora Hobson", note="Ad Hoc Request - Afternoon 11/12"):
    return {
        "id": pid, "createdAt": "2026-12-10T14:27:13Z",
        "approvedAt": "2026-12-10T15:00:00Z" if approved else None,
        "approvedBy": {"name": {"fullName": "Erika Maneja"}} if approved else None,
        "rejectedAt": "2026-12-10T15:00:00Z" if rejected else None,
        "rejectedBy": {"name": {"fullName": "Sam Staff"}} if rejected else None,
        "rejectionMessage": "Room full" if rejected else None,
        "total": "75.00", "note": note,
        "child": {"id": f"child-{pid}", "name": {"fullName": child}, "group": {"title": "Hatchlings"}},
        "sessionBookings": [{"purchaseDate": "2026-12-11", "sessionTime": {"from": "13:00:00", "to": "18:30:00"},
                             "sessionAvailability": {"session": {"title": "Afternoon"}}}],
        "productBookings": [],
    }


class FakeClient:
    """Returns purchases by filter: `pending`, `approved`, `rejected` lists of raw purchases."""

    def __init__(self, pending=(), approved=(), rejected=(), fail=False):
        self.lists = {"pending": list(pending), "approved": list(approved), "rejected": list(rejected)}
        self.fail = fail
        self.calls = []

    def execute(self, path, variables, op):
        self.calls.append(dict(variables))
        if self.fail:
            raise RuntimeError("famly down")
        key = "approved" if variables.get("approved") is True else "rejected" if variables.get("rejected") else "pending"
        return {"data": {"finance": {"purchases": {"filter": {"purchases": self.lists[key], "cursor": None}}}}}


class FakeNotifier:
    def __init__(self, post_ok=True, update_ok=True):
        self.posts, self.updates, self.notices = [], [], []
        self.post_ok, self.update_ok = post_ok, update_ok

    def post(self, text):
        self.posts.append(text)
        return f"C1:{len(self.posts)}.0" if self.post_ok else None

    def update(self, ref, text):
        self.updates.append((ref, text))
        return self.update_ok

    def notice(self, text):
        self.notices.append(text)
        return True


class AdhocRequestsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "r.sqlite3"
        patcher = mock.patch.object(reads, "sites", return_value=SITES)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_pass(self, client, notifier, **kw):
        return runner.run_pass(client, notifier, db=self.db, **kw)

    def test_new_request_posted_once_with_details(self):
        client, n = FakeClient(pending=[purchase("p1")]), FakeNotifier()
        self.run_pass(client, n)
        self.run_pass(client, n)
        self.assertEqual(len(n.posts), 1)
        text = n.posts[0]
        for part in ("Nora Hobson", "Westminster", "Hatchlings", "Fri 11 Dec 2026: Afternoon 13:00-18:30",
                     "£75.00", "Ad Hoc Request", "childProfile/child-p1"):
            self.assertIn(part, text)
        self.assertEqual(client.calls[0]["institutionSetIds"], ["inst-w"])
        self.assertIs(client.calls[0]["approved"], False)

    def test_already_approved_in_pending_list_is_ignored(self):
        n = FakeNotifier()
        self.run_pass(FakeClient(pending=[purchase("p1", approved=True)]), n)
        self.assertEqual(n.posts, [])
        self.assertEqual(store.known_ids(self.db), set())

    def test_approved_and_rejected_edit_the_message(self):
        n = FakeNotifier()
        self.run_pass(FakeClient(pending=[purchase("p1"), purchase("p2")]), n)
        counts = self.run_pass(FakeClient(approved=[purchase("p1", approved=True)],
                                          rejected=[purchase("p2", rejected=True)]), n)
        self.assertEqual(counts["resolved"], 2)
        texts = dict(n.updates)
        self.assertIn("approved* by Erika Maneja", texts["C1:1.0"])
        self.assertIn("rejected* by Sam Staff", texts["C1:2.0"])
        self.assertIn("Room full", texts["C1:2.0"])
        self.assertEqual(store.counts(self.db), {"approved": 1, "rejected": 1})

    def test_gone_when_in_neither_list(self):
        n = FakeNotifier()
        self.run_pass(FakeClient(pending=[purchase("p1")]), n)
        self.run_pass(FakeClient(), n)
        self.assertIn("no longer pending", n.updates[0][1])
        self.assertEqual(store.counts(self.db), {"gone": 1})

    def test_failed_famly_read_changes_nothing(self):
        n = FakeNotifier()
        self.run_pass(FakeClient(pending=[purchase("p1")]), n)
        with self.assertRaises(RuntimeError):
            self.run_pass(FakeClient(fail=True), n)
        self.assertEqual(n.updates, [])
        self.assertEqual(store.counts(self.db), {"pending": 1})

    def test_failed_post_and_failed_update_are_retried(self):
        n = FakeNotifier(post_ok=False)
        self.run_pass(FakeClient(pending=[purchase("p1")]), n)
        self.assertEqual(store.known_ids(self.db), set())
        n.post_ok = True
        self.run_pass(FakeClient(pending=[purchase("p1")]), n)
        self.assertEqual(len(n.posts), 2)
        n.update_ok = False
        self.run_pass(FakeClient(approved=[purchase("p1", approved=True)]), n)
        self.assertEqual(store.counts(self.db), {"pending": 1})
        n.update_ok = True
        self.run_pass(FakeClient(approved=[purchase("p1", approved=True)]), n)
        self.assertEqual(store.counts(self.db), {"approved": 1})

    def test_baseline_records_without_posting_and_resolves_silently(self):
        n = FakeNotifier()
        self.run_pass(FakeClient(pending=[purchase("p1")]), n, baseline=True)
        self.run_pass(FakeClient(pending=[purchase("p1")]), n)
        self.run_pass(FakeClient(approved=[purchase("p1", approved=True)]), n)
        self.assertEqual((n.posts, n.updates), ([], []))
        self.assertEqual(store.counts(self.db), {"approved": 1})

    def test_digest_lists_pending_and_no_names_in_logs_or_phone_in_slack(self):
        n = FakeNotifier()
        client = FakeClient(pending=[purchase("p1", note="call me on 07700 900123"), purchase("p2", approved=True)])
        with mock.patch.object(runner, "logger") as log:
            self.run_pass(client, n)
        logged = " ".join(str(a) for c in log.method_calls for a in c.args)
        self.assertIn("p1", logged)
        self.assertNotIn("Nora", logged)
        self.assertNotIn("07700", n.posts[0])
        self.assertEqual(runner.run_digest(client, n, today=date(2026, 12, 12)), 1)
        self.assertIn("waiting 2 days", n.notices[0])
        self.assertIn("Nora Hobson (Westminster)", n.notices[0])
        runner.run_digest(FakeClient(), n)
        self.assertIn("none outstanding", n.notices[1])


if __name__ == "__main__":
    unittest.main()
