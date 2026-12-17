"""Archiving Xero contacts of inactive families: who is inactive, what counts as open, guard, cap, the way back."""

import argparse
import os
from unittest import mock

from actions.xero_sync import archive, auto, cli, contacts as cs, invoices as iv, runs, store
from core import xero
from tests.test_xero_auto import AutoBase
from tests.test_xero_client import CITY, Base, FakeSession, Resp
from tests.test_xero_contacts_sync import FakeXero as ContactsFake
from tests.test_xero_contacts_sync import Tmp, contact, payer
from tests.test_xero_invoices_sync import FakeXero as InvoicesFake
from tests.test_xero_invoices_sync import SyncBase, inv, line

ID = "/11111111-2222-3333-4444-555555555555"
PATH = "/api.xro/2.0/Contacts"


class Fake(ContactsFake):
    open_ids: set = set()

    def open_contact_ids(self):
        return set(self.open_ids)


class ArchiveTests(Tmp):
    def setUp(self):
        super().setUp()
        self.posts = []
        self.link("bp1", "x1")
        self.client = Fake([contact("x1", account="BP0001CW", name="Pat Parent")])

    def link(self, pid, cid):
        code = store.allocate(pid, "HDCW", "CW", self.path)
        store.mark_linked(pid, cid, self.path)
        return code

    def go(self, payers=None, active=("other",), live=True, **kw):
        payers = [payer("bp1", kids=("c1",)), payer("z", kids=("other",))] if payers is None else payers
        return archive.run_site("HDCW", payers, set(active), self.client, live, self.posts.append,
                                store_path=self.path, **kw)

    def outcome(self, **kw):
        rows = self.go(**kw)
        return (rows[0].outcome, rows[0].note) if rows else None

    def test_no_active_child_is_archived_once_and_told(self):
        self.assertEqual(self.outcome(), (archive.ARCHIVED, ""))
        self.assertEqual(self.client.saves, [("x1", {"ContactStatus": "ARCHIVED"})])
        self.assertIn("Pat Parent (BP0001CW)", self.posts[0])
        self.assertEqual(self.outcome(), (archive.ALREADY, ""))
        self.assertEqual((len(self.client.saves), len(self.posts)), (1, 1))

    def test_payer_gone_from_famly_is_archived(self):
        self.assertEqual(self.outcome(payers=[payer("z", kids=("other",))]), (archive.ARCHIVED, ""))

    def test_one_active_sibling_keeps_it(self):
        self.assertIsNone(self.outcome(payers=[payer("bp1", kids=("left", "c2"))], active=("c2",)))
        self.assertEqual(self.client.saves, [])

    def test_shared_contact_needs_every_payer_inactive(self):
        store.set_shared("bp2", "bp1", "HDCW", self.path)
        both = [payer("bp1", kids=("c1",)), payer("bp2", kids=("c2",)), payer("z", kids=("other",))]
        self.assertIsNone(self.outcome(payers=both, active=("c2",)))
        self.assertIsNone(self.outcome(payers=both[1:], active=("c2",)))  # the primary is gone, its sharer is not
        self.assertEqual(self.outcome(payers=both), (archive.ARCHIVED, ""))

    def test_dry_run_writes_and_posts_nothing(self):
        self.assertEqual(self.outcome(live=False), (archive.WOULD_ARCHIVE, ""))
        self.assertEqual((self.client.saves, self.posts), ([], []))

    def test_open_in_xero_keeps_it(self):
        self.client.open_ids = {"x1"}
        self.assertEqual(self.outcome(), (archive.OPEN, "open_in_xero"))
        self.assertEqual(self.client.saves, [])

    def test_unfinished_famly_invoice_keeps_it(self):
        for status, note in ((store.INV_HELD, "amount"), (store.INV_PENDING, None),
                             (store.INV_PUSHED, "changed_after_push")):
            with self.subTest(status=status):
                store.set_invoice("f1", "HDCW", status, self.path, note=note, bill_payer_id="bp1")
                self.assertEqual(self.outcome(), (archive.OPEN, "famly_invoice_unfinished"))
        store.set_invoice("f1", "HDCW", store.INV_PUSHED, self.path, note=None)
        self.assertEqual(self.outcome(), (archive.ARCHIVED, ""))

    def test_held_invoice_without_payer_keeps_only_a_gone_payers_contact(self):
        store.set_invoice("f1", "HDCW", store.INV_HELD, self.path, note="amount")
        self.assertEqual(self.outcome(payers=[payer("z", kids=("other",))]),
                         (archive.OPEN, "held_invoice_without_payer"))
        self.assertEqual(self.outcome(), (archive.ARCHIVED, ""))

    def test_empty_famly_lists_or_failed_reads_archive_nothing(self):
        for kw in ({"payers": []}, {"active": ()}):
            with self.subTest(kw=kw), self.assertRaises(xero.XeroError):
                self.go(**kw)
        self.client.open_contact_ids = mock.Mock(side_effect=xero.XeroError("503"))
        with self.assertRaises(xero.XeroError):
            self.go()
        self.assertEqual(self.client.saves, [])

    def test_contact_missing_recoded_or_unknown_status_is_skipped(self):
        for c, note in (([], "contact_missing"), ([contact("x1", account="HD0001CW")], "code_differs"),
                        ([contact("x1", account="BP0001CW", status="GDPRREQUEST")], "contact_status_unknown")):
            with self.subTest(note=note):
                self.client.contacts = c
                self.assertEqual(self.outcome(), (archive.SKIPPED, note))
        self.assertEqual(self.client.saves, [])

    def test_codes_and_other_sites_limit_what_is_touched(self):
        self.link("bp2", "x2")
        store.allocate("bp9", "HDWEST", "WM", self.path)
        store.mark_linked("bp9", "x9", self.path)
        self.client.contacts += [contact("x2", account="BP0002CW"), contact("x9", account="BP0001WM")]
        self.assertEqual([r.code for r in self.go(codes={"BP0002CW"})], ["BP0002CW"])
        self.assertEqual([r.code for r in self.go()], ["BP0001CW", "BP0002CW"])
        self.assertNotIn("x9", [s[0] for s in self.client.saves])

    def test_over_the_cap_none_are_archived_and_it_is_posted_once(self):
        self.link("bp2", "x2")
        self.client.contacts.append(contact("x2", account="BP0002CW"))
        for _ in range(2):
            self.assertEqual({r.outcome for r in self.go(cap=1)}, {archive.OVER_CAP})
        self.assertEqual((self.client.saves, len(self.posts)), ([], 1))
        self.assertEqual({r.outcome for r in self.go(cap=2)}, {archive.ARCHIVED})

    def test_xero_refusal_is_posted_once_and_others_go_on(self):
        self.client.fail = xero.XeroError("bad", 400, ["no"])
        self.assertEqual(self.outcome(), (archive.REJECTED, ""))
        self.go()
        self.assertEqual(len(self.posts), 1)

    def test_stopped_run_still_tells_what_was_archived(self):
        self.link("bp2", "x2")
        self.client.contacts.append(contact("x2", account="BP0002CW"))
        real = self.client.save_contact
        self.client.save_contact = lambda b, c: real(b, c) if c == "x1" else (_ for _ in ()).throw(
            xero.XeroError("down", 503))
        with self.assertRaises(xero.XeroError):
            self.go()
        self.assertIn("BP0001CW", self.posts[0])
        self.assertNotIn("BP0002CW", self.posts[0])


class WayBackTests(Tmp):
    """contacts.py: an archived contact comes back only for an active payer (no archive / unarchive loop)."""

    def setUp(self):
        super().setUp()
        self.posts = []
        store.allocate("bp1", "HDCW", "CW", self.path)
        store.mark_linked("bp1", "x", self.path)
        self.client = ContactsFake([contact("x", account="BP0001CW", name="Old Name", status="ARCHIVED")])

    def run_contacts(self, payers, active):
        return cs.run_site("HDCW", "CW", payers, {}, self.client, True, self.posts.append, store_path=self.path,
                           active_children=lambda: set(active))

    def test_inactive_left_archived_with_no_write_or_hold(self):
        rows = self.run_contacts([payer()], {"other"})
        self.assertEqual(rows[0].outcome, cs.LINKED_ARCHIVED)
        self.assertIn(cs.LINKED_ARCHIVED, auto.QUIET_CONTACTS)
        self.assertEqual((self.client.saves, self.posts), ([], []))
        self.assertEqual(store.contact_for("bp1", self.path), "x")  # a late invoice still finds it

    def test_active_again_is_unarchived(self):
        self.run_contacts([payer()], {"c1"})
        self.assertEqual(self.client.saves[0][1]["ContactStatus"], "ACTIVE")

    def test_active_children_read_only_when_needed_and_never_empty(self):
        with self.assertRaises(xero.XeroError):
            self.run_contacts([payer()], set())
        self.client.contacts[0]["ContactStatus"] = "ACTIVE"
        self.run_contacts([payer()], set())  # nothing archived: not read, so no error

    def test_sharer_active_unarchives_the_primarys_contact(self):
        twins = [payer("bp1", kids=("left",)), payer("bp2", kids=("c2",))]  # same name and email
        rows = self.run_contacts(twins, {"c2"})
        self.assertEqual(self.client.saves[0][1]["ContactStatus"], "ACTIVE")
        self.assertEqual(rows[1].outcome, cs.SHARED)

    def test_refused_unarchive_is_held_with_its_own_text(self):
        self.client.fail = xero.XeroError("bad", 400, ["no"])
        self.assertEqual(self.run_contacts([payer()], {"c1"})[0].note, cs.UNARCHIVE_REFUSED)
        self.assertIn("unarchive it by hand", self.posts[0])


class InvoiceTests(SyncBase):
    def test_new_invoice_unarchives_first_and_an_active_contact_is_not_written(self):
        client = InvoicesFake()
        client.contact_status = "ARCHIVED"
        self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        self.assertEqual(client.writes[0], ("contact", {"ContactStatus": "ACTIVE"}))
        self.run_site(client, [inv([line("PURCHASE", 6.0)], no=102)])
        self.assertEqual(self.kinds(client), ["contact", "invoice", "invoice"])

    def test_refused_unarchive_holds_the_invoice(self):
        client = InvoicesFake()
        client.contact_status, client.fail_contact = "ARCHIVED", xero.XeroError("bad", 400, ["no"])
        for _ in range(2):
            run = self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        self.assertEqual((run.rows[0].outcome, run.rows[0].note), (iv.HELD, "contact_archived"))
        self.assertEqual((self.kinds(client), len(self.posts)), (["contact"] * 2, 1))  # told once
        client.fail_contact = None  # unarchived (or allowed) later: pushed once
        self.run_site(client, [inv([line("PURCHASE", 5.0)])])
        self.assertEqual(self.kinds(client), ["contact"] * 3 + ["invoice"])

    def test_held_invoice_gets_its_payer_stored(self):
        self.run_site(InvoicesFake(), [inv([line("PURCHASE", 5.0)], amount=9.0)])
        self.assertEqual(store.unfinished_invoice_payers("HDCW", self.path), {"bp1"})


class GuardTests(Base):
    def test_archiving_is_one_existing_contact_and_nothing_else(self):
        ok = {"Contacts": [{"ContactStatus": "ARCHIVED"}]}
        self.assertEqual(xero.check_write("POST", PATH + ID, ok), "Contacts")
        for method, path, body in (
                ("POST", PATH, ok), ("PUT", PATH, ok),
                ("POST", PATH + ID, {"Contacts": [{"ContactStatus": "ARCHIVED", "Name": "x"}]}),
                ("POST", PATH + ID, {"contactstatus": "ARCHIVED", "name": "x"}),
                ("POST", PATH + ID, {"Contacts": [{"ContactStatus": "ARCHIVED"}] * 2}),
                ("POST", PATH + ID, {"Contacts": [{"ContactStatus": "GDPRREQUEST"}]}),
                ("POST", PATH + ID, {"Contacts": [{"ContactStatus": "archived"}]})):
            with self.subTest(body=body, path=path), self.assertRaises(xero.XeroWriteRefused):
                xero.check_write(method, path, body)

    def read(self, **kinds):
        bodies = [Resp(200, {k: kinds.get(k, [])}) for k in ("Invoices", "CreditNotes", "Overpayments", "Prepayments")]
        return self.client(FakeSession(gets=[Resp(200, CITY)] + bodies)).open_contact_ids()

    def test_every_kind_of_open_item_counts_and_settled_ones_do_not(self):
        def item(status, cid):
            return {"Status": status, "Contact": {"ContactID": cid}}
        self.assertEqual(self.read(Invoices=[item("DRAFT", "a"), item("AUTHORISED", "b"), item("PAID", "n")],
                                   CreditNotes=[item("AUTHORISED", "c"), item("VOIDED", "n")],
                                   Overpayments=[item("AUTHORISED", "d"), item("PAID", "n")],
                                   Prepayments=[item("AUTHORISED", "e"), item("NEW", "f")]), set("abcdef"))

    def test_unreadable_open_items_raise(self):
        for bad in ({"CreditNotes": None}, {"Invoices": [{"Status": "AUTHORISED"}]}, {"Prepayments": ["x"]}):
            with self.subTest(bad=bad), self.assertRaises(xero.XeroError):
                self.read(**bad)

    def test_open_items_read_to_the_last_page(self):
        full = [{"Status": "PAID"}] * 100
        last = [{"Status": "AUTHORISED", "Contact": {"ContactID": "z"}}]
        s = FakeSession(gets=[Resp(200, CITY), Resp(200, {"Invoices": full}), Resp(200, {"Invoices": last}),
                              *(Resp(200, {k: []}) for k in ("CreditNotes", "Overpayments", "Prepayments"))])
        self.assertEqual(self.client(s).open_contact_ids(), {"z"})


class FamlyReadTests(Tmp):
    def gql(self, listing):
        return mock.Mock(execute=mock.Mock(return_value={"data": {"children": {"listBySiteIds": listing},
                                                                  "billPayers": {"listBySiteIds": listing}}}))

    def test_active_children_asks_from_today_and_never_returns_a_partial_list(self):
        gql = self.gql({"result": [{"id": "c1"}], "next": None})
        self.assertEqual(runs.active_children("site", gql), {"c1"})
        self.assertEqual(gql.execute.call_args.kwargs["variables"]["timeRange"], archive.today_onwards())
        for bad in (None, {}, {"result": None}, {"result": [{"id": "c1"}, {"id": None}]}, {"result": ["x"]}):
            with self.subTest(bad=bad), self.assertRaises(xero.XeroError):
                runs.active_children("site", self.gql(bad))

    def test_malformed_bill_payer_list_raises(self):
        for bad in (None, {}, {"result": None}):
            with self.subTest(bad=bad), self.assertRaises(xero.XeroError):
                cs.read_bill_payers(self.gql(bad), "site")


    def test_archiving_never_takes_an_unreadable_payer_for_a_gone_one(self):
        good = {"billPayerId": "bp1", "children": [{"childId": "c1"}]}
        for bad in ("x", {"children": []}, {"billPayerId": "bp2", "children": None},
                    {"billPayerId": "bp2", "children": [{"childId": None}]}):
            with self.subTest(bad=bad), mock.patch.object(runs, "_site_id", return_value="s"), \
                    mock.patch.object(archive, "run_site") as run:
                out = runs.archive_site("HDCW", self.gql({"result": [good, bad], "next": None}), True, None)
                self.assertFalse(out.ok)
                run.assert_not_called()
        fine = [good, {"billPayerId": "bp3", "children": []}, {"billPayerId": "bp4", "deletedAt": "x"}]
        got = cs.read_bill_payers(self.gql({"result": fine, "next": None}), "s", strict=True)
        self.assertEqual([p.id for p in got], ["bp1"])


class NightlyTests(AutoBase):
    def setUp(self):
        super().setUp()
        self.archive_site = mock.patch.object(runs, "archive_site", return_value=runs.SiteResult(summary={})).start()

    def switch(self, value):
        mock.patch.dict(os.environ, {"XERO_CONTACT_ARCHIVE": value}).start()

    def test_only_nightly_with_the_switch_on_after_both_syncs(self):
        self.sync(run_all=True)
        self.switch("on")
        self.event("hdcity", "InvoiceEvent", "2026-12-14T10:00:00+00:00", "e1")
        self.sync()
        self.invoices_result = runs.SiteResult(summary="failed: x")
        self.sync(run_all=True)
        self.archive_site.assert_not_called()
        self.invoices_result = runs.SiteResult(summary={})
        self.sync(run_all=True)
        self.assertEqual(self.archive_site.call_args.kwargs["cap"], archive.NIGHTLY_CAP)

    def test_failure_posted_once_and_mark_still_moves(self):
        self.switch("on")
        e1 = self.event("hdcity", "InvoiceEvent", "2026-12-14T10:00:00+00:00", "e1")
        self.archive_site.side_effect = RuntimeError("down")
        self.sync(run_all=True)
        self.sync(run_all=True)
        self.assertEqual(sum("archiving failed" in p for p in self.posts), 1)
        self.assertEqual(store.get_mark("HDCITY", self.path), e1)


class CommandTests(Tmp):
    def args(self, **kw):
        return argparse.Namespace(**{"site": None, "code": None, "confirm": False, **kw})

    def test_refuses_confirm_without_live_mode_and_unknown_codes(self):
        with mock.patch.dict(os.environ, {"XERO_SYNC_MODE": "dry"}), \
                mock.patch.object(runs, "archive_site") as site, \
                mock.patch.object(archive, "known_codes", return_value={"BP0001CW": "HDCW"}):
            for a in (self.args(confirm=True), self.args(code=["BP9999CW"]),
                      self.args(site="HDCITY", code=["BP0001CW"])):
                with self.subTest(a=a), self.assertRaises(SystemExit):
                    cli.ContactsArchive.handle(a)
        site.assert_not_called()
