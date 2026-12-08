"""The `child_creation` action (any pipeline or stage: child, contacts and bill payer only) and ONE bill payer per
child with every parent contact as an invoice recipient. Fakes only; ids and codes only."""

import os
import unittest
from unittest import mock

from actions.child_creation import web as child_creation_web
from actions.onboard import config, store
from actions.onboard_dry_run import links
from actions.onboard_dry_run import runner as dry
from tests.test_onboard_bill_payer import BPCase, payer
from tests.test_onboard_phase2 import DEAL
from tests.test_registry_stage4 import DEAL_PROPS, FakeExists, FakeRegistry, cand

SESSION_DAY = "2026-10-21"


class ChildCreationWorkerTests(BPCase):
    def setUp(self):
        super().setUp()
        os.environ["ONBOARD_ALLOWED_DEAL_IDS"] = "999"            # this deal is NOT allow-listed
        self.hub.stages["s-adhoc"] = ("Ad Hoc", "Ad Hoc Completed")
        self.hub.deals[DEAL].update({"dealstage": "s-adhoc", "actual_start_date_1": "",
                                     "ad_hoc_date_1": SESSION_DAY, "ad_hoc_date_2": "2026-11-04"})
        plain = self.hub.get_deal
        self.extra_reads = []

        def get_deal(deal_id, extra_properties=()):
            self.extra_reads.append(tuple(extra_properties))
            return plain(deal_id)
        self.hub.get_deal = get_deal

    def enqueue(self, deal=DEAL):
        return store.enqueue(deal, config.mode(), source=config.CHILD_CREATION_SOURCE)

    def test_an_old_ad_hoc_deal_creates_child_contacts_and_one_payer_after_approval(self):
        self.run_to_approval()                                        # Gate A, any pipeline/stage, no allow-list
        self.assertEqual(self.famly.child_creates, [])                # nothing before the click
        self.approve()
        result = self.run_worker()
        self.assertEqual(result["status"], store.DONE)
        self.assertEqual(len(self.famly.child_creates), 1)
        relation = self.famly.child_creates[0]["sitesRelation"][0]
        self.assertTrue(str(relation["firstDay"]).startswith(SESSION_DAY))   # the first ad hoc session
        self.assertIn("lastDay", relation)                            # the 4th-birthday end date is always sent
        self.assertEqual(len(self.famly.payers), 1)                   # ONE payer
        self.assertEqual(len(self.famly.recipient_writes), 2)         # both parents receive invoices
        self.assertIn(("ad_hoc_date_1",), [r[:1] for r in self.extra_reads if r])

    def test_a_child_creation_job_never_sends_the_enrolment_form(self):
        from tests.test_enrolment_form import FakeInternal
        internal = FakeInternal()
        self.deps.internal = internal
        with mock.patch.dict(os.environ, {"ENROLMENT_FORM": "on"}):
            self.run_through()
        self.assertEqual(len(self.famly.child_creates), 1)
        self.assertEqual(internal.calls, [])

    def test_no_bill_payer_label_picks_one_contact(self):
        for link in self.hub.assoc[("deals", DEAL, "contacts")]:
            link["types"] = [{"typeId": 3, "label": None}]
        self.run_to_approval()
        self.approve()
        self.assertEqual(self.run_worker()["status"], store.DONE)
        self.assertEqual(len(self.famly.payers), 1)
        self.assertEqual(len(self.famly.recipient_writes), 2)

    def test_other_sources_keep_their_guards(self):
        store.enqueue(DEAL, config.mode())                            # a plain CLI job: allow-list applies
        self.assertEqual(self.run_worker()["status"], store.HELD)
        self.assertEqual(self.famly.child_creates, [])

    def test_no_start_date_and_no_session_holds(self):
        self.hub.deals[DEAL].update({"ad_hoc_date_1": "", "ad_hoc_date_2": ""})
        self.enqueue()
        self.assertEqual(self.run_worker()["status"], store.HELD)
        self.assertIn("start_date_missing", self.job().last_error_code or "")
        self.assertEqual(self.famly.child_creates, [])


    def test_a_dry_enqueued_job_is_never_written_live(self):
        os.environ["ONBOARD_MODE"] = "dry"
        self.enqueue()
        os.environ["ONBOARD_MODE"] = "live"
        self.assertEqual(self.run_worker()["status"], store.HELD)          # enqueued dry: never written live
        self.assertEqual(self.famly.child_creates, [])


class RegistryKindTests(unittest.TestCase):
    def test_an_ad_hoc_pipeline_deal_records_an_adhoc_child(self):
        from actions.onboard import worker
        self.assertEqual(worker._registry_kind({"stage": {"pipeline": " Ad  Hoc "}}), "adhoc")
        self.assertEqual(worker._registry_kind({"stage": {"pipeline": "Operations"}}), "operations")
        self.assertEqual(worker._registry_kind({}), "operations")


class AdhocRecipientStageTests(unittest.TestCase):
    """actions/adhoc/new_child.recipient_stage: every parent the plan lists, bill payer first, each on its own."""

    def run_stage(self, section, codes):
        from actions.adhoc import new_child
        from actions.onboard import bill_payer_writes as bpw
        contacts = [links.DealContact("c1", "a@x.org", True), links.DealContact("c2", "b@x.org", False)]
        sent = []

        def fake_link(*, public, contact_id, payer_id, read, lookup):
            sent.append(contact_id)
            code = codes.get(contact_id, bpw.RECIPIENT_LINKED)
            if code == "boom":
                raise RuntimeError("x")
            return bpw.LinkResult(code, sent=True)
        payer_result = bpw.StageResult("bill_payer_created", "bp1")
        plan = {"siteId": "s1", "billPayer": section}
        with mock.patch.object(bpw, "link_recipient", side_effect=fake_link):
            out = new_child.recipient_stage(None, None, plan, contacts, {"c1": "f1", "c2": "f2"}, payer_result,
                                            lambda _s: None)
        return out, sent

    def test_every_listed_parent_is_linked_and_one_failure_does_not_stop_the_next(self):
        section = {"recipient": "will_add", "recipients": [
            {"hubspotContactId": "c1", "state": "will_add"}, {"hubspotContactId": "c2", "state": "will_add"}]}
        (results, problem), sent = self.run_stage(section, {"f1": "boom"})
        self.assertEqual(sent, ["f1", "f2"])                                # bill payer first, each once
        self.assertEqual(results, [("c1", "bill_payer_recipient_unconfirmed"), ("c2", "bill_payer_recipient_linked")])
        self.assertTrue(problem)
        section["recipients"][1]["state"] = "already_linked"
        (results, problem), sent = self.run_stage(section, {})
        self.assertEqual((sent, problem), (["f1"], False))                 # already linked: nothing sent

    def test_a_plan_approved_before_recipients_existed_links_only_the_bill_payer(self):
        (results, problem), sent = self.run_stage({"recipient": "will_add"}, {})
        self.assertEqual((sent, results, problem), (["f1"], [("c1", "bill_payer_recipient_linked")], False))
        self.assertEqual(self.run_stage({"recipient": "already_linked"}, {})[1], [])


class CreateOnlyRegistryTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"ONBOARD_JOIN": "on"})
        env.start()
        self.addCleanup(env.stop)

    def join(self, found):
        plan = {"holds": [], "warnings": []}
        child, different = dry.DryRun(None, FakeExists(), registry=FakeRegistry(found))._registry_join(
            DEAL_PROPS, DEAL, plan, create_only=True)
        return child, different, plan["holds"]

    def test_an_exact_ad_hoc_match_is_asked_never_joined(self):
        child, _diff, holds = self.join([cand()])
        self.assertIsNone(child)
        self.assertEqual(holds, [{"reason": "registry_same_child_question", "childId": "k1", "childIds": ["k1"]}])

    def test_same_holds_with_nothing_created_and_different_creates(self):
        self.assertEqual(self.join([cand(decision="same")]),
                         (None, set(), [{"reason": dry.REGISTRY_SAME_CHILD_EXISTS, "childIds": ["k1"]}]))
        self.assertEqual(self.join([cand(decision="different")]), (None, {"k1"}, []))


def contact(cid, email="", labelled=True, named=True):
    return links.DealContact(cid, email, labelled, has_first_and_last_name=named,
                             props={"hs_additional_emails": ""})


class ChooseBillPayerTests(unittest.TestCase):
    def test_one_labelled_or_none_is_left_alone(self):
        one = [contact("5", "a@x.org"), contact("3", "b@x.org", labelled=False)]
        self.assertFalse(links.choose_bill_payer(one))
        self.assertEqual([c.is_bill_payer for c in one], [True, False])
        none = [contact("5", "a@x.org", labelled=False)]
        self.assertFalse(links.choose_bill_payer(none))
        self.assertFalse(none[0].is_bill_payer)                        # never guessed

    def test_the_oldest_complete_contact_wins_else_the_existing_famly_payer(self):
        both = [contact("2", "", named=True), contact("7", "b@x.org"), contact("9", "c@x.org")]
        self.assertTrue(links.choose_bill_payer(both))
        self.assertEqual([c.is_bill_payer for c in both], [False, True, False])    # "2" has no email
        self.assertTrue(links.choose_bill_payer(both, {"c@x.org"}))
        self.assertEqual([c.is_bill_payer for c in both], [False, False, True])    # already a Famly payer
        self.assertTrue(links.choose_bill_payer(both, {"b@x.org", "c@x.org"}))     # two on payers: the rule
        self.assertEqual([c.is_bill_payer for c in both], [False, True, False])


class WebhookTests(BPCase):
    def test_queues_a_child_creation_job_and_refuses_bad_ids_and_mode_off(self):
        data, status = child_creation_web.handle({"action": "child_creation", "dealId": int(DEAL)})
        self.assertEqual((status, data["outcome"]), (200, "queued"))
        self.assertEqual(self.job().source, config.CHILD_CREATION_SOURCE)
        self.assertEqual(child_creation_web.handle({"dealId": "12a"})[1], 400)
        os.environ["ONBOARD_MODE"] = "off"
        self.assertEqual(child_creation_web.handle({"dealId": "77"})[0]["outcome"], "refused_mode_off")

    def test_two_labelled_parents_make_one_payer_and_both_are_recipients(self):
        self.hub.assoc[("deals", DEAL, "contacts")][1]["types"] = [{"typeId": 91, "label": "Bill Payer"}]
        self.famly.payers.append(payer("ben.b@example.org", children={}, pid="p-ben"))   # Ben is already a payer
        self.run_to_approval()
        self.approve()
        self.run_worker()
        self.assertEqual(len(self.famly.payers), 1)                                     # attached, none created
        self.assertEqual({w["billPayerId"] for w in self.famly.recipient_writes}, {"p-ben"})
        self.assertEqual(len(self.famly.recipient_writes), 2)


if __name__ == "__main__":
    unittest.main()
