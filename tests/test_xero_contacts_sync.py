"""xero-contacts-sync: BP code store, match rules, write order and retry, holds, dry runs."""

import tempfile
import unittest
from pathlib import Path

from actions.xero_sync import contacts as cs
from actions.xero_sync import store
from core import xero


class Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "xero_sync.sqlite3"

    def tearDown(self):
        self.dir.cleanup()


class StoreTests(Tmp):
    def test_codes_count_per_site_and_are_stable(self):
        a = store.allocate("bp1", "HDCW", "CW", self.path)
        b = store.allocate("bp2", "HDCW", "CW", self.path)
        c = store.allocate("bp3", "HDCITY", "CL", self.path)
        self.assertEqual((a, b, c), ("BP0001CW", "BP0002CW", "BP0001CL"))
        self.assertEqual(store.allocate("bp1", "HDCW", "CW", self.path), "BP0001CW")
        self.assertEqual(store.get("bp1", self.path)["status"], store.PENDING)

    def test_held_without_code_then_allocated_and_numbers_never_reused(self):
        self.assertTrue(store.mark_held("bp1", "HDCW", "urn_only", self.path))
        self.assertFalse(store.mark_held("bp1", "HDCW", "urn_only", self.path))  # same note: no repost
        self.assertTrue(store.mark_held("bp1", "HDCW", "email_only", self.path))
        store.allocate("bp2", "HDCW", "CW", self.path)
        self.assertEqual(store.allocate("bp1", "HDCW", "CW", self.path), "BP0002CW")
        store.mark_held("bp2", "HDCW", "xero_rejected", self.path)  # keeps its code
        self.assertEqual(store.get("bp2", self.path)["code"], "BP0001CW")
        self.assertEqual(store.allocate("bp3", "HDCW", "CW", self.path), "BP0003CW")

    def test_format_guards(self):
        with self.assertRaises(ValueError):
            store.format_code(10000, "CW")
        with self.assertRaises(ValueError):
            store.format_code(1, "C1")


def payer(pid="bp1", email="Parent@Example.com", kids=("c1",), name="Pat Parent"):
    return cs.BillPayer(pid, name, email.lower(), list(kids))


def contact(cid, email="", account="", name="Old Name", status="ACTIVE", persons=None):
    return {"ContactID": cid, "Name": name, "EmailAddress": email, "AccountNumber": account,
            "ContactStatus": status, "ContactPersons": persons or []}


class MatchTests(unittest.TestCase):
    def v(self, contacts, urns=frozenset({"HD0001CW"}), p=None, taken=lambda c: False):
        verdict, c = cs.match(p or payer(), set(urns), contacts, taken)
        return verdict if c is None else (verdict, c["ContactID"])

    def test_email_alone_links(self):
        self.assertEqual(self.v([contact("x", "PARENT@example.com", "")]), ("link", "x"))

    def test_best_signal_wins(self):
        email, urn, name = (contact("e", "parent@example.com"), contact("u", "", "HD0001CW"),
                            contact("n", "", "", name="Pat Parent"))
        self.assertEqual(self.v([name, urn, email]), ("link", "e"))
        self.assertEqual(self.v([name, urn]), ("link", "u"))
        self.assertEqual(self.v([contact("un", "", "HD0001CW", name="Pat Parent"), urn]), ("link", "un"))

    def test_equal_matches_pick_one_active_first(self):
        self.assertEqual(self.v([contact("a", "parent@example.com"), contact("b", "parent@example.com")]),
                         ("link", "a"))
        self.assertEqual(self.v([contact("a", "parent@example.com", status="ARCHIVED"),
                                 contact("b", "parent@example.com")]), ("link", "b"))

    def test_archived_contacts_are_never_candidates(self):
        live = contact("n", "", "", name="Pat Parent")
        self.assertEqual(self.v([contact("a", "parent@example.com", status="ARCHIVED"), live]), ("link", "n"))
        self.assertEqual(self.v([contact("a", "parent@example.com", status="ARCHIVED")]), "create")

    def test_same_named_candidate_preferred_over_a_rename_clash(self):
        other = contact("o", "parent@example.com", "HD0001CW", name="Old Name")  # email + URN: scores higher
        named = contact("n", "parent@example.com", "", name="Pat Parent")       # email + name
        self.assertEqual(self.v([other, named]), ("link", "n"))
        self.assertEqual(self.v([other]), ("link", "o"))

    def test_urn_only_with_another_email_creates(self):
        self.assertEqual(self.v([contact("x", "someone@else.com", "HD0001CW")]), "create")
        self.assertEqual(self.v([contact("x", "", "HD0001CW")]), ("link", "x"))
        self.assertEqual(self.v([contact("x", "theirs@x.com", "HD0001CW")], p=payer(email="")), ("link", "x"))

    def test_name_only_links_whatever_the_email(self):
        self.assertEqual(self.v([contact("x", "someone@else.com", "", name="  pat   PARENT ")]), ("link", "x"))

    def test_urn_and_name_link_despite_another_email(self):
        self.assertEqual(self.v([contact("x", "backup@else.com", "HD0001CW", name="Pat Parent")]), ("link", "x"))

    def test_taken_contacts_are_never_candidates(self):
        mine, theirs = contact("m", "", "", name="Pat Parent"), contact("t", "parent@example.com")
        self.assertEqual(self.v([theirs, mine], taken=lambda c: c is theirs), ("link", "m"))
        self.assertEqual(self.v([theirs], taken=lambda c: True), "create")

    def test_sibling_value_with_another_familys_child_never_links_on_urn_alone(self):
        self.assertEqual(self.v([contact("x", "", "HD0001CW / HD0077CW", name="Other")]), "create")
        self.assertEqual(self.v([contact("x", "", "HD0001CW / HD0002CW", name="Other")],
                                urns={"HD0001CW", "HD0002CW"}), ("link", "x"))
        self.assertEqual(self.v([contact("x", "", "HD0001CWX", name="Other")]), "create")

    def test_nothing_matches_creates(self):
        self.assertEqual(self.v([contact("y", "other@x.com", "HD9999CW", name="Someone Else")]), "create")
        self.assertEqual(self.v([]), "create")

    def test_unnamed_contact_person_dropped_not_sent_empty(self):
        extras = cs.link_extras(contact("x", persons=[{"EmailAddress": "a@b.c"}, {"FirstName": "Al"}]))
        self.assertEqual(extras["ContactPersons"], [{"FirstName": "Al", "LastName": "", "EmailAddress": "",
                                                     "IncludeInEmails": False}])
        self.assertEqual(cs.link_extras(contact("x", persons=[{"EmailAddress": "a@b.c"}]))["ContactPersons"], [])


class FakeGql:
    def __init__(self, nodes):
        self.nodes = nodes

    def execute(self, query_path, variables, operation_name):
        return {"data": {"billPayers": {"listBySiteIds": {"result": self.nodes, "next": None}}}}


class ReadBillPayersTests(unittest.TestCase):
    def node(self, pid, email, recipients, name="Pat Parent"):
        return {"billPayerId": pid, "name": name, "email": email, "deletedAt": None,
                "children": [{"childId": "c"}], "invoiceRecipients": recipients}

    def test_missing_email_falls_back_to_the_recipients(self):
        one = [{"name": "Pat Parent", "email": "One@X.com"}, {"name": "Sam Other", "email": "one@x.com"}]
        two = [{"name": "Sam Other", "email": "sam@x.com"}, {"name": " pat  parent ", "email": "Pat@X.com"}]
        nomatch = [{"name": "Sam Other", "email": "sam@x.com"}, {"name": "Lee Other", "email": "lee@x.com"}]
        got = cs.read_bill_payers(FakeGql([self.node("own", "Me@X.com", two), self.node("one", None, one),
                                           self.node("named", "", two), self.node("nomatch", "", nomatch),
                                           self.node("zero", "", [{"name": "Pat Parent", "email": None}])]),
                                  "site")
        self.assertEqual([(p.id, p.email, p.email_source) for p in got],
                         [("own", "me@x.com", "famly"), ("one", "one@x.com", "recipient"),
                          ("named", "pat@x.com", "recipient"), ("nomatch", "", "none"), ("zero", "", "none")])


UUID = "0b6b7705-4ea6-4dd3-b11a-38ecaf50f4ee"  # the real guard wants a uuid path


class FakeXero:
    def __init__(self, contacts=(), fail=None):
        self.contacts = [dict(c) for c in contacts]
        self.saves = []
        self.fail = fail

    def list_contacts(self):
        return [dict(c) for c in self.contacts]

    def save_contact(self, body, contact_id=None):
        xero.check_write("POST" if contact_id else "PUT",
                         f"/api.xro/2.0/Contacts{'/' + UUID if contact_id else ''}", {"Contacts": [body]})
        self.saves.append((contact_id, dict(body)))
        if self.fail:
            raise self.fail
        if contact_id:
            c = next(c for c in self.contacts if c["ContactID"] == contact_id)
            c.update(body)
            return dict(c)
        c = dict(contact(f"new{len(self.saves)}"), **body)
        self.contacts.append(c)
        return dict(c)


class SyncTests(Tmp):
    def run_site(self, client, payers, live=True, urns=None):
        self.posts = getattr(self, "posts", [])
        return cs.run_site("HDCW", "CW", payers, urns if urns is not None else {"c1": "HD0001CW"}, client, live,
                           self.posts.append, store_path=self.path)

    def test_create_stores_code_first_and_never_sends_an_email(self):
        client = FakeXero()
        rows = self.run_site(client, [payer()])
        self.assertEqual(rows[0].outcome, cs.CREATED)
        self.assertEqual(client.saves, [(None, {"Name": "Pat Parent", "AccountNumber": "BP0001CW"})])
        self.assertEqual(store.get("bp1", self.path)["status"], store.LINKED)

    def test_link_clears_email_and_sets_code(self):
        client = FakeXero([contact("x", "parent@example.com", "HD0001CW")])
        rows = self.run_site(client, [payer()])
        self.assertEqual(rows[0].outcome, cs.LINKED_EXISTING)
        self.assertEqual(client.saves, [("x", {"Name": "Pat Parent", "AccountNumber": "BP0001CW",
                                               "EmailAddress": ""})])

    def test_failed_write_keeps_pending_code_and_retry_makes_no_second_contact(self):
        client = FakeXero(fail=xero.XeroError("boom", 500))
        with self.assertRaises(xero.XeroError):
            self.run_site(client, [payer()])
        self.assertEqual(store.get("bp1", self.path)["status"], store.PENDING)
        # the write had reached Xero after all: the contact now carries the code
        client = FakeXero([contact("n1", "", "BP0001CW", name="Pat Parent")])
        rows = self.run_site(client, [payer()])
        self.assertEqual(rows[0].outcome, cs.LINKED_OK)
        self.assertEqual(client.saves, [])
        self.assertEqual(store.get("bp1", self.path)["status"], store.LINKED)

    def test_pending_code_reused_when_the_write_never_landed(self):
        with self.assertRaises(xero.XeroError):
            self.run_site(FakeXero(fail=xero.XeroError("boom", 500)), [payer()])
        client = FakeXero()
        self.run_site(client, [payer()])
        self.assertEqual(client.saves[0][1]["AccountNumber"], "BP0001CW")

    def test_rejected_write_held_and_posted_once(self):
        for _ in range(2):
            rows = self.run_site(FakeXero(fail=xero.XeroError("dup", 400)), [payer()])
        self.assertEqual(rows[0].note, cs.XERO_REJECTED)
        self.assertEqual(len(self.posts), 1)
        self.assertIn("Pat Parent", self.posts[0])
        self.assertNotIn("example.com", self.posts[0])

    def test_hold_writes_nothing_to_xero(self):
        client = FakeXero()
        rows = self.run_site(client, [payer("bp0", "parent@example.com", ("c0",), name="Other Person"), payer()])
        self.assertEqual((rows[1].outcome, rows[1].note), (cs.HELD, cs.ALREADY_CODED))
        self.assertEqual(len(client.saves), 1)
        self.assertIsNone(store.get("bp1", self.path)["code"])

    def test_contact_already_carrying_a_bp_code_is_skipped(self):
        client = FakeXero([contact("x", "parent@example.com", "BP0007CW")])
        rows = self.run_site(client, [payer()])
        self.assertEqual(rows[0].outcome, cs.CREATED)
        self.assertEqual(client.saves[0][0], None)  # a new contact; x untouched

    def test_linked_payer_only_name_updated(self):
        self.run_site(FakeXero(), [payer()])
        client = FakeXero([contact("n1", "", "BP0001CW", name="Pat Parent")])
        self.assertEqual(self.run_site(client, [payer(name="Pat New")])[0].outcome, cs.NAME_UPDATED)
        self.assertEqual(client.saves, [("n1", {"Name": "Pat New"})])

    def test_linked_code_gone_from_xero_stays_held_every_run(self):
        self.run_site(FakeXero(), [payer()])
        for _ in range(3):
            client = FakeXero([contact("x", "parent@example.com", "HD0001CW")])  # would otherwise link/create
            rows = self.run_site(client, [payer()])
            self.assertEqual(rows[0].note, cs.CODE_CONTACT_MISSING)
            self.assertEqual(client.saves, [])
        self.assertEqual(len(self.posts), 1)

    def _linked_then_recoded(self):
        self.run_site(FakeXero(), [payer()])
        cid = store.get("bp1", self.path)["xero_contact_id"]
        return cid, FakeXero([contact(cid, "", "HD1093CD", name="Pat Parent")])  # same contact, code overwritten

    def test_overwritten_code_put_back_on_the_same_contact_once(self):
        cid, client = self._linked_then_recoded()
        self.assertEqual(self.run_site(client, [payer()], live=False)[0].outcome, cs.WOULD_RESTORE_CODE)
        self.assertEqual(client.saves, [])
        self.assertEqual(self.run_site(client, [payer()])[0].outcome, cs.CODE_RESTORED)
        self.assertEqual(client.saves, [(cid, {"AccountNumber": "BP0001CW"})])
        self.assertEqual(self.run_site(client, [payer()])[0].outcome, cs.LINKED_OK)  # code found again
        self.assertEqual(len(client.saves), 1)
        self.assertEqual(store.contact_for("bp1", self.path), cid)

    def test_overwritten_code_on_archived_or_recoded_contact_stays_held(self):
        for acct, status in (("HD1093CD", "ARCHIVED"), ("BP0009CW", "ACTIVE")):
            first = FakeXero()
            self.run_site(first, [payer()])
            cid = store.get("bp1", self.path)["xero_contact_id"]
            client = FakeXero([contact(cid, "", acct, name="Pat Parent", status=status)])
            self.assertEqual(self.run_site(client, [payer()])[0].note, cs.CODE_CONTACT_MISSING)
            self.assertEqual(client.saves, [])

    def test_two_payers_matching_one_contact_in_one_run(self):
        client = FakeXero([contact("x", "parent@example.com", "HD0001CW")])
        rows = self.run_site(client, [payer("bp1"), payer("bp2", name="Sam Other")])  # different person
        self.assertEqual(rows[0].outcome, cs.LINKED_EXISTING)
        self.assertEqual((rows[1].outcome, rows[1].note), (cs.HELD, cs.ALREADY_CODED))
        self.assertEqual(len(client.saves), 1)

    def test_two_payers_matching_one_contact_dry_run(self):
        rows = self.run_site(FakeXero([contact("x", "parent@example.com", "HD0001CW")]),
                             [payer("bp1"), payer("bp2", name="Sam Other")], live=False)
        self.assertEqual([r.outcome for r in rows], [cs.WOULD_LINK, cs.HELD])

    def test_duplicate_payers_share_one_code_and_contact(self):
        client = FakeXero([contact("x", "parent@example.com", "HD0001CW")])
        dupes = [payer("bp1", kids=("c1",)), payer("bp2", kids=("c2",))]  # same name + email (tax-free childcare)
        rows = self.run_site(client, dupes, urns={"c1": "HD0001CW", "c2": "HD0002CW"})
        self.assertEqual([(r.outcome, r.code) for r in rows], [(cs.LINKED_EXISTING, "BP0001CW"), (cs.SHARED, "BP0001CW")])
        self.assertEqual(len(client.saves), 1)
        self.assertEqual(store.code_for("bp2", self.path), "BP0001CW")
        self.assertIsNone(store.get("bp2", self.path))  # never a code of its own
        rows = self.run_site(client, list(reversed(dupes)), urns={"c1": "HD0001CW", "c2": "HD0002CW"})  # rerun
        self.assertEqual(sorted(r.outcome for r in rows), sorted([cs.LINKED_OK, cs.SHARED]))
        self.assertEqual(len(client.saves), 1)
        self.assertEqual(self.posts, [])

    def test_second_parent_of_the_same_child_gets_its_own_contact(self):
        client = FakeXero([contact("x", "", "HD0001CW", name="Mum Parent")])
        rows = self.run_site(client, [payer("m", "mum@x.com", name="Mum Parent"),
                                      payer("d", "dad@x.com", name="Dad Parent")])  # both pay for c1 (HD0001CW)
        self.assertEqual([r.outcome for r in rows], [cs.LINKED_EXISTING, cs.CREATED])

    def test_email_match_beats_an_earlier_name_only_match(self):
        client = FakeXero([contact("x", "real@x.com", "", name="Pat Parent")])
        rows = self.run_site(client, [payer("bp1", "pat@x.com", ("c1",)),  # name only, runs first
                                      payer("bp2", "real@x.com", ("c2",), name="Pat P. Parent")], urns={})
        self.assertEqual({r.bill_payer_id: r.outcome for r in rows}, {"bp1": cs.CREATED, "bp2": cs.LINKED_EXISTING})
        self.assertEqual(rows[1].xero_contact_id, "x")

    def test_rejected_link_retried_once_with_name_code_and_no_email(self):
        class PickyXero(FakeXero):
            def save_contact(self, body, contact_id=None):
                if "ContactPersons" in body:
                    self.saves.append((contact_id, dict(body)))
                    raise xero.XeroError("rejected", 400, ["Contact person invalid"])
                return super().save_contact(body, contact_id)
        c = contact("x", "parent@example.com", persons=[{"FirstName": "A", "EmailAddress": "a@x.com"}])
        client = PickyXero([c])
        rows = self.run_site(client, [payer()])
        self.assertEqual(rows[0].outcome, cs.LINKED_EXISTING)
        self.assertEqual(client.saves[1][1], {"Name": "Pat Parent", "AccountNumber": "BP0001CW", "EmailAddress": ""})
        self.assertEqual(len(self.posts), 1)  # person email / still archived flagged for a manual fix
        self.assertIn("Pat Parent", self.posts[0])
        self.assertEqual(cs.rejections[0][1], ["Contact person invalid"])

    def test_link_rejected_twice_is_held_once(self):
        client = FakeXero([contact("x", "parent@example.com", persons=[{"FirstName": "A"}])])
        client.fail = xero.XeroError("rejected", 400, ["nope"])
        rows = self.run_site(client, [payer()])
        self.assertEqual((rows[0].outcome, rows[0].note), (cs.HELD, cs.XERO_REJECTED))
        self.assertEqual(len(client.saves), 2)
        self.assertEqual(store.get("bp1", self.path)["code"], "BP0001CW")  # kept for the next run

    def test_link_never_renames_into_another_active_contacts_name(self):
        client = FakeXero([contact("o", "parent@example.com", "HD0001CW", name="Old Name"),
                           contact("t", "theirs@x.com", "BP0009CW", name="Pat Parent")])  # taken: has a code
        rows = self.run_site(client, [payer()])
        self.assertEqual(rows[0].outcome, cs.LINKED_EXISTING)
        self.assertNotIn("Name", client.saves[0][1])
        rows = self.run_site(client, [payer()])  # rerun: linked, no rename attempt
        self.assertEqual(rows[0].outcome, cs.LINKED_OK)
        self.assertEqual(len(client.saves), 1)

    def test_limit_never_splits_a_duplicate_pair(self):
        store.allocate("bp1", "HDCW", "CW", self.path)  # bp1 is the primary (it has the code), listed last
        client = FakeXero([contact("x", "", "BP0001CW", name="Pat Parent")])
        dupes = [payer("bp0", "other@x.com", ("c0",), name="Other"), payer("bp2", kids=("c2",)), payer("bp1")]
        rows = cs.run_site("HDCW", "CW", dupes, {}, client, True, [].append, limit=2, store_path=self.path)
        self.assertEqual({r.bill_payer_id: r.outcome for r in rows},
                         {"bp0": cs.CREATED, "bp1": cs.LINKED_OK, "bp2": cs.SHARED})
        self.assertIsNone(store.get("bp2", self.path))  # never a code of its own
        self.assertEqual(len(client.saves), 1)  # only bp0's new contact

    def test_shared_payer_whose_pair_broke_is_held_not_matched(self):
        client = FakeXero()
        self.run_site(client, [payer("bp1"), payer("bp2", kids=("c2",))])
        rows = self.run_site(client, [payer("bp1"), payer("bp2", "changed@x.com", ("c2",))])
        self.assertEqual({r.bill_payer_id: (r.outcome, r.note) for r in rows},
                         {"bp1": (cs.LINKED_OK, ""), "bp2": (cs.HELD, cs.SHARE_BROKEN)})
        self.assertEqual(len(client.saves), 1)

    def test_all_shared_whose_primary_left_are_held_not_crashed(self):
        client = FakeXero()
        self.run_site(client, [payer("bp1"), payer("bp2", kids=("c2",)), payer("bp3", kids=("c3",))])
        rows = self.run_site(client, [payer("bp1", "changed@x.com"), payer("bp2", kids=("c2",)),
                                      payer("bp3", kids=("c3",)), payer("bp9", "n@x.com", ("c9",), name="Next")])
        self.assertEqual({r.bill_payer_id: (r.outcome, r.note) for r in rows},
                         {"bp1": (cs.LINKED_OK, ""), "bp2": (cs.HELD, cs.SHARE_BROKEN),
                          "bp3": (cs.HELD, cs.SHARE_BROKEN), "bp9": (cs.CREATED, "")})

    def test_held_duplicate_row_cleared_once_shared(self):
        client = FakeXero([contact("x", "parent@example.com")])
        self.run_site(client, [payer("bp0", "parent@example.com", ("c0",), name="Other Person"), payer("bp1"), payer("bp2", kids=("c2",))])
        self.assertEqual(store.get("bp2", self.path)["status"], store.HELD)
        rows = self.run_site(client, [payer("bp1"), payer("bp2", kids=("c2",))])  # bp0 gone: x is coded, bp1 creates
        self.assertEqual([r.outcome for r in rows], [cs.CREATED, cs.SHARED])
        self.assertEqual(store.get("bp2", self.path)["status"], store.SHARED)
        self.assertEqual(store.code_for("bp2", self.path), "BP0002CW")

    def test_duplicate_with_its_own_code_keeps_it(self):
        store.allocate("bp1", "HDCW", "CW", self.path)
        store.allocate("bp2", "HDCW", "CW", self.path)
        client = FakeXero([contact("x", "", "BP0001CW", name="Pat Parent"), contact("y", "", "BP0002CW", name="Pat Parent")])
        rows = self.run_site(client, [payer("bp1"), payer("bp2", kids=("c2",))])
        self.assertEqual([r.outcome for r in rows], [cs.LINKED_OK, cs.LINKED_OK])
        self.assertEqual(store.shared_primary("bp2", self.path), "")

    def test_duplicate_payers_dry_run_and_create(self):
        dupes = [payer("bp1"), payer("bp2", kids=("c2",))]
        rows = self.run_site(FakeXero(), dupes, live=False)
        self.assertEqual([r.outcome for r in rows], [cs.WOULD_CREATE, cs.WOULD_SHARE])
        client = FakeXero()
        rows = self.run_site(client, dupes)
        self.assertEqual([r.outcome for r in rows], [cs.CREATED, cs.SHARED])
        self.assertEqual(len(client.saves), 1)  # one contact for both

    def test_duplicate_of_a_held_primary_is_held(self):
        client = FakeXero()
        rows = self.run_site(client, [payer("bp0", "parent@example.com", ("c0",), name="Other Person"), payer("bp1"), payer("bp2", kids=("c2",))])
        self.assertEqual([(r.outcome, r.note) for r in rows],
                         [(cs.CREATED, ""), (cs.HELD, cs.ALREADY_CODED), (cs.HELD, cs.PRIMARY_HELD)])
        self.assertEqual(len(client.saves), 1)

    def test_primary_is_the_payer_that_already_has_a_code(self):
        store.allocate("bp1", "HDCW", "CW", self.path)
        client = FakeXero([contact("x", "", "BP0001CW", name="Pat Parent")])
        rows = self.run_site(client, [payer("bp2", kids=("c2",)), payer("bp1")])
        self.assertEqual({r.bill_payer_id: r.outcome for r in rows}, {"bp1": cs.LINKED_OK, "bp2": cs.SHARED})

    def test_missing_famly_email_noted_in_the_csv_row(self):
        p = payer(email="")
        p.email_source = "none"
        self.assertEqual(self.run_site(FakeXero(), [p])[0].note, "famly_payer_email_missing")  # live create
        rec = payer("bp9", "rec@x.com", ("c9",), name="Rec Payer")
        rec.email_source = "recipient"
        rows = self.run_site(FakeXero([contact("x", "other@x.com", "HD0009CW")]), [rec], urns={"c9": "HD0009CW"})
        self.assertEqual((rows[0].outcome, rows[0].note), (cs.CREATED, "famly_payer_email_missing_used_recipient"))

    def test_two_payers_sharing_a_recipient_email_second_held(self):
        a, b = payer("bp1", "rec@x.com", ("c1",)), payer("bp2", "rec@x.com", ("c2",), name="Sam Other")
        for p in (a, b):
            p.email_source = "recipient"
        rows = self.run_site(FakeXero([contact("x", "rec@x.com")]), [a, b], urns={})
        self.assertEqual([r.outcome for r in rows], [cs.LINKED_EXISTING, cs.HELD])

    def test_link_clears_person_emails_and_overwrites_account(self):
        c = contact("x", "parent@example.com", "HD0042CW / TBC",
                    persons=[{"FirstName": "Pat", "LastName": "P", "EmailAddress": "pat@x.com", "IncludeInEmails": True}])
        client = FakeXero([c])
        rows = self.run_site(client, [payer()])
        self.assertEqual(rows[0].outcome, cs.LINKED_EXISTING)
        body = client.saves[0][1]
        self.assertEqual(body["AccountNumber"], "BP0001CW")
        self.assertEqual(body["EmailAddress"], "")
        self.assertNotIn("ContactStatus", body)
        self.assertEqual(body["ContactPersons"], [{"FirstName": "Pat", "LastName": "P", "EmailAddress": "",
                                                   "IncludeInEmails": False}])
        self.assertEqual(self.posts, [])

    def test_person_email_xero_kept_is_flagged_not_held(self):
        class Keeps(FakeXero):
            def save_contact(self, body, contact_id=None):
                saved = super().save_contact(body, contact_id)
                saved["ContactPersons"] = [{"EmailAddress": "kept@x.com"}]
                return saved
        rows = self.run_site(Keeps([contact("x", "parent@example.com", persons=[{"EmailAddress": "a@b.c"}])]),
                             [payer()])
        self.assertEqual(rows[0].outcome, cs.LINKED_EXISTING)
        self.assertEqual(len(self.posts), 1)
        self.assertIn("kept a contact person's email", self.posts[0])
        self.assertNotIn("kept@x.com", self.posts[0])

    def test_coded_contact_archived_is_unarchived(self):
        client = FakeXero([contact("x", "", "BP0001CW", name="Pat Parent", status="ARCHIVED")])
        store.allocate("bp1", "HDCW", "CW", self.path)
        rows = self.run_site(client, [payer()])
        self.assertEqual(rows[0].outcome, cs.NAME_UPDATED)
        self.assertEqual(client.saves[0][1], {"Name": "Pat Parent", "ContactStatus": "ACTIVE"})

    def test_holds_go_to_slack_as_one_summary(self):
        payers = [payer(f"a{i}", f"p{i}@x.com", (f"c{i}",), name=f"First {i}") for i in range(35)] + \
                 [payer(f"b{i}", f"p{i}@x.com", (f"d{i}",), name=f"Second {i}") for i in range(35)]
        client = FakeXero()
        self.run_site(client, payers, urns={})
        self.assertEqual(len(self.posts), 1)
        self.assertIn("35 bill payer(s) newly held", self.posts[0])
        self.assertIn("and 5 more", self.posts[0])
        self.assertNotIn("@x.com", self.posts[0])
        self.run_site(client, payers, urns={})
        self.assertEqual(len(self.posts), 1)  # same holds next run: no new post

    def test_holds_posted_even_if_a_later_payer_stops_the_run(self):
        class Boom(FakeXero):
            def save_contact(self, body, contact_id=None):
                raise xero.XeroError("down", 503)
        store.allocate("bp0", "HDCW", "CW", self.path)
        client = Boom([contact("x", "", "BP0001CW"), contact("y", "", "BP0001CW")])  # bp0's code twice: held
        with self.assertRaises(xero.XeroError):
            self.run_site(client, [payer("bp0", "p0@x.com", ("c0",), name="P Zero"),
                                   payer("bp1", "new@x.com", ("c1",), name="P One")], urns={})
        self.assertEqual(len(self.posts), 1)
        self.assertIn("1 bill payer(s) newly held", self.posts[0])

    def test_second_payer_same_name_no_email_gets_a_new_contact(self):
        for live in (True, False):
            with self.subTest(live=live):
                path = Path(self.dir.name) / f"s{live}.sqlite3"
                rows = cs.run_site("HDCW", "CW", [payer("bp1", "", ("c1",)), payer("bp2", "", ("c2",))],
                                   {}, FakeXero([contact("x", "", "", name="Pat Parent")]), live, [].append,
                                   store_path=path)
                self.assertEqual([r.outcome for r in rows], [cs.LINKED_EXISTING, cs.CREATED] if live
                                 else [cs.WOULD_LINK, cs.WOULD_CREATE])

    def test_split_billing_second_payer_of_same_child_created(self):
        client = FakeXero()
        rows = self.run_site(client, [payer("bp1", "a@x.com"), payer("bp2", "b@x.com")])
        self.assertEqual([r.outcome for r in rows], [cs.CREATED, cs.CREATED])
        self.assertEqual([s[1]["AccountNumber"] for s in client.saves], ["BP0001CW", "BP0002CW"])

    def test_same_code_on_two_xero_contacts_is_held(self):
        self.run_site(FakeXero(), [payer()])
        client = FakeXero([contact("a", "", "BP0001CW"), contact("b", "", "BP0001CW")])
        rows = self.run_site(client, [payer()])
        self.assertEqual(rows[0].note, cs.AMBIGUOUS)
        self.assertEqual(client.saves, [])

    def test_dry_run_writes_nothing(self):
        client = FakeXero([contact("x", "parent@example.com", "HD0001CW")])
        rows = self.run_site(client, [payer(), payer("bp2", "new@x.com", ("c2",)), payer("bp3", "", ("c3",))],
                             live=False, urns={"c1": "HD0001CW", "c2": "HD0002CW", "c3": "HD0003CW"})
        self.assertEqual([r.outcome for r in rows], [cs.WOULD_LINK, cs.WOULD_CREATE, cs.WOULD_CREATE])
        self.assertEqual(client.saves, [])
        self.assertEqual(store.all_rows(self.path), [])
        self.assertEqual(self.posts, [])


if __name__ == "__main__":
    unittest.main()
