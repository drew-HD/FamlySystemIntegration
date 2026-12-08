"""Enrolment form: the guard, the variables, send-once, and the onboarding and ad hoc worker hooks."""

import os
import unittest
from pathlib import Path
from unittest import mock

from actions.adhoc import store as adhoc_store
from actions.enrolment_form import runner
from actions.onboard import store
from core.client import GraphQLHTTPError
from tests.test_adhoc_new_child import NewChildCase
from tests.test_onboard_bill_payer import BPCase

CHILD = "49d897d8-a2d8-4ff8-932e-f5c6615e3537"


def ok_reply(total=1, error=None):
    return {"data": {"attendance": {"customRegistrationForm": {"sendEmailForRecipients": {
        "emailBatchResult": [{"status": "SENT", "errorMessage": error}], "totalChildrenToContact": total}}}}}


class FakeInternal:
    def __init__(self, replies=None):
        self.calls = []
        self.replies = list(replies or [])

    def execute(self, query_path, variables, operation_name):
        self.calls.append((operation_name, variables, Path(query_path).read_text()))
        reply = self.replies.pop(0) if self.replies else ok_reply()
        if isinstance(reply, Exception):
            raise reply
        return reply


class On(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ENROLMENT_FORM": "on"})
        patcher.start()
        self.addCleanup(patcher.stop)


class RunnerTests(On):
    def test_the_captured_request_for_one_child(self):
        client = FakeInternal()
        self.assertEqual(runner.after_contacts(client, CHILD, ["created"]), runner.SENT)
        op, variables, text = client.calls[0]
        self.assertEqual(op, "EnrolmentFormSend")
        self.assertEqual(variables, {"formId": "1e01467b-dd34-42e7-acb3-c623e80a0888",
                                     "siteSetId": "f063972a-60bc-4d1e-a3cb-680c1c097122",
                                     "recipients": [f"Famly.Daycare:Child|{CHILD}|CHILDREN"]})
        runner.assert_mutation(text)
        self.assertNotIn("recipientemail", text.lower())            # no names or emails come back

    def test_the_guard_refuses_any_other_mutation(self):
        for bad in ("mutation EnrolmentFormSend($a: A) { children { delete(ids: $a) { ok } } }",
                    "mutation EnrolmentFormSend($a: A) { sendEmailForRecipients(x: $a) { ok } create(y: $a) { ok } }",
                    "mutation EnrolmentFormSend($a: A) { sendEmailForRecipients(x: $a) { ok } sendReminder(id: \"x\") { ok } }",
                    "query X { a }"):
            with self.assertRaises(AssertionError):
                runner.assert_mutation(bad)

    def test_failures_are_unconfirmed_and_never_resent(self):
        for reply in (GraphQLHTTPError("x", 500, ""), TimeoutError(), ok_reply(total=0), ok_reply(error="bounced"),
                      {"data": None}):
            client = FakeInternal([reply])
            self.assertEqual(runner.after_contacts(client, CHILD, ["present"]), runner.UNCONFIRMED)
            self.assertEqual(len(client.calls), 1)

    def test_nothing_is_sent_when_off_or_without_a_contact(self):
        client = FakeInternal()
        self.assertIsNone(runner.after_contacts(client, CHILD, ["contact_error", "readback_failed"]))
        with mock.patch.dict(os.environ, {"ENROLMENT_FORM": "off"}):
            self.assertIsNone(runner.after_contacts(client, CHILD, ["created"]))
        self.assertEqual(client.calls, [])


class OnboardHookTests(BPCase):
    def setUp(self):
        super().setUp()
        self.internal = FakeInternal()
        self.deps.internal = self.internal
        os.environ["ENROLMENT_FORM"] = "on"
        self.addCleanup(os.environ.pop, "ENROLMENT_FORM", None)

    def test_a_new_child_with_contacts_gets_the_form_once(self):
        result = self.run_through()
        self.assertEqual(result["status"], store.DONE)
        self.assertEqual(len(self.internal.calls), 1)
        child_id = self.job().child_id
        self.assertEqual(self.internal.calls[0][1]["recipients"], [f"Famly.Daycare:Child|{child_id}|CHILDREN"])
        self.assertIn("enrolmentform:enrolment_form_sent", self.job().outcomes)

    def test_an_unconfirmed_send_is_a_flag_and_the_job_still_finishes(self):
        self.internal.replies = [GraphQLHTTPError("x", 500, "")]
        result = self.run_through()
        self.assertEqual(result["status"], store.DONE)
        self.assertEqual(len(self.internal.calls), 1)
        self.assertIn("enrolment_form_unconfirmed", self.done_codes())


class AdhocHookTests(NewChildCase):
    def test_the_new_ad_hoc_child_gets_the_form_once(self):
        internal = FakeInternal()
        original = self.deps
        self.deps = lambda plans: _with(original(plans), internal)
        with mock.patch.dict(os.environ, {"ENROLMENT_FORM": "on"}):
            job, _ = self.go()
        self.assertEqual(len(internal.calls), 1)
        self.assertIn("enrolmentform:enrolment_form_sent", job.outcomes)
        self.assertEqual(job.status, adhoc_store.DONE)


def _with(deps, internal):
    deps.internal = internal
    return deps


if __name__ == "__main__":
    unittest.main()
