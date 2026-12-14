import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions.famly_webhook import store as events
from actions.xero_sync import auto, runs, store


def ok(rows=(), payer_ids=None):
    return runs.SiteResult(rows=list(rows), summary={"x": 1}, payer_ids=payer_ids)


class AutoBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "x.sqlite3"
        self.events = Path(self.dir.name) / "e.sqlite3"
        self.posts = []
        self.calls = []
        p1 = mock.patch.object(runs, "contacts_site", side_effect=self.fake_contacts)
        p2 = mock.patch.object(runs, "invoices_site", side_effect=self.fake_invoices)
        p1.start(), p2.start()
        self.addCleanup(mock.patch.stopall)
        self.contacts_result = ok(payer_ids={"bp1"})
        self.invoices_result = ok()

    def tearDown(self):
        self.dir.cleanup()

    def fake_contacts(self, site, gql, live, post, limit=None):
        self.calls.append(("contacts", site, live))
        return self.contacts_result

    def fake_invoices(self, site, gql, rest, live, post, ask, limit=None):
        self.calls.append(("invoices", site, live))
        return self.invoices_result

    def event(self, site, kind, at, eid):
        """Queue one webhook; returns its rowid (the mark)."""
        with events.connect(self.events) as conn:
            cur = conn.execute("INSERT INTO famly_events (event_id, site, object_type, operation, status, "
                               "received_at, updated_at) VALUES (?, ?, ?, 'Created', 'queued', ?, ?)",
                               (eid, site, kind, at, at))
            conn.commit()
            return cur.lastrowid

    def sync(self, site="HDCITY", run_all=False, live=True):
        return auto.sync_site(site, run_all, live, None, None, self.posts.append, None, store_path=self.path,
                              events_path=self.events)


class TriggerTests(AutoBase):
    def test_no_events_no_run(self):
        self.event("hdcity", "PaymentEvent", "2026-12-14T10:00:00+00:00", "e0")  # payments are ignored
        self.assertEqual(self.sync(), {"due": False})
        self.assertEqual(self.calls, [])

    def test_event_runs_only_its_site_contacts_then_invoices_and_moves_mark(self):
        e1 = self.event("hdcity", "BillpayerEvent", "2026-12-14T10:00:00+00:00", "e1")
        self.assertFalse(self.sync("HDWEST")["due"])
        self.assertTrue(self.sync("HDCITY")["due"])
        self.assertEqual(self.calls, [("contacts", "HDCITY", True), ("invoices", "HDCITY", True)])
        self.assertEqual(store.get_mark("HDCITY", self.path), e1)
        self.calls.clear()
        self.assertFalse(self.sync("HDCITY")["due"])  # handled: the next pass is idle
        self.event("hdcity", "InvoiceEvent", "2026-12-14T10:00:00+00:00", "e2")  # same second: still seen
        self.assertTrue(self.sync("HDCITY")["due"])

    def test_failed_invoices_keep_the_mark_and_post_once(self):
        e1 = self.event("hdcity", "InvoiceEvent", "2026-12-14T10:00:00+00:00", "e1")
        self.invoices_result = runs.SiteResult(summary="failed: Xero 503")
        self.sync()
        self.sync()
        self.assertEqual(store.get_mark("HDCITY", self.path), 0)
        self.assertEqual(sum("failed" in p for p in self.posts), 1)
        self.invoices_result = ok()
        self.sync()
        self.assertEqual(store.get_mark("HDCITY", self.path), e1)
        self.invoices_result = runs.SiteResult(summary="failed: again")
        self.event("hdcity", "InvoiceEvent", "2026-12-14T11:00:00+00:00", "e2")
        self.sync()
        self.assertEqual(sum("failed" in p for p in self.posts), 2)  # cleared by the success, so posted again

    def test_failed_contacts_skip_invoices(self):
        self.event("hdcity", "BillpayerEvent", "2026-12-14T10:00:00+00:00", "e1")
        self.contacts_result = runs.SiteResult(summary="failed: x")
        self.sync()
        self.assertEqual([c[0] for c in self.calls], ["contacts"])

    def test_dry_run_never_moves_mark_or_posts(self):
        self.event("hdcity", "InvoiceEvent", "2026-12-14T10:00:00+00:00", "e1")
        self.invoices_result = runs.SiteResult(summary="failed: x")
        self.sync(live=False)
        self.assertEqual(store.get_mark("HDCITY", self.path), 0)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.calls[0], ("contacts", "HDCITY", False))


    def test_famly_error_fails_only_that_site(self):
        self.event("hdcity", "InvoiceEvent", "2026-12-14T10:00:00+00:00", "e1")
        self.contacts_result = None
        with mock.patch.object(runs, "contacts_site", side_effect=RuntimeError("famly down")):
            out = self.sync()
        self.assertEqual(out["contacts"], "failed: RuntimeError")
        self.assertEqual(store.get_mark("HDCITY", self.path), 0)
        self.assertEqual(sum("failed" in p for p in self.posts), 1)

    def test_mark_never_goes_back(self):
        store.set_mark("HDCITY", 5, self.path)
        store.set_mark("HDCITY", 3, self.path)
        self.assertEqual(store.get_mark("HDCITY", self.path), 5)


class NightlyTests(AutoBase):
    def test_all_moves_mark_past_events(self):
        e1 = self.event("hdcity", "BillpayerEvent", "2026-12-14T10:00:00+00:00", "e1")
        self.sync(run_all=True)
        self.assertEqual(store.get_mark("HDCITY", self.path), e1)

    def test_dry_all_counts_gone_without_posting(self):
        store.allocate("bp2", "HDCITY", "CL", self.path)
        self.assertEqual(self.sync(run_all=True, live=False)["gone_codes"], 1)
        self.assertEqual(self.posts, [])

    def test_all_runs_without_events_and_lists_gone_payers_once(self):
        store.allocate("bp1", "HDCITY", "CL", self.path)
        store.allocate("bp2", "HDCITY", "CL", self.path)
        store.allocate("bp9", "HDWEST", "WM", self.path)  # another site: never listed here
        self.assertTrue(self.sync(run_all=True)["due"])
        self.sync(run_all=True)
        gone = [p for p in self.posts if "no longer in Famly" in p]
        self.assertEqual(len(gone), 1)
        self.assertIn("BP0002CL", gone[0])
        self.assertNotIn("BP0001CL", gone[0])
        self.assertNotIn("bp9", gone[0])
        self.contacts_result = ok(payer_ids={"bp1", "bp2"})  # back in Famly: cleared
        self.sync(run_all=True)
        self.contacts_result = ok(payer_ids={"bp1"})
        self.sync(run_all=True)
        self.assertEqual(len([p for p in self.posts if "no longer in Famly" in p]), 2)


class SwitchTests(unittest.TestCase):
    def test_lock_held_skips_quietly(self):
        from contextlib import contextmanager

        @contextmanager
        def held(_path):
            yield False
        env = {"XERO_SYNC_MODE": "live", "XERO_AUTO_SYNC": "on"}
        with mock.patch.dict(os.environ, env), mock.patch("core.worker_loop.file_lock", held), \
                mock.patch("actions.pull_roster.runner._public_client"), mock.patch("core.rest_client.RestClient"), \
                mock.patch.object(auto, "sync_site") as sync:
            self.assertIn("lock", auto.handle(None, False, True)["note"])
        sync.assert_not_called()

    def test_confirm_needs_auto_switch_on(self):
        env = {"XERO_SYNC_MODE": "live", "XERO_AUTO_SYNC": "off"}
        with mock.patch.dict(os.environ, env), mock.patch.object(auto, "sync_site") as sync:
            self.assertEqual(auto.handle(None, False, True)["mode"], "off")
        sync.assert_not_called()

    def test_confirm_needs_live_mode(self):
        with mock.patch.dict(os.environ, {"XERO_SYNC_MODE": "dry", "XERO_AUTO_SYNC": "on"}):
            with self.assertRaises(SystemExit):
                auto.handle(None, False, True)


if __name__ == "__main__":
    unittest.main()
