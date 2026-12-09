"""famly-bill-payer-ref-probe: test-child-only guard, --confirm, minimal update body, CLEARED detection, restore."""

import copy
import unittest

from actions.xero_probe import bp_ref

BP = {"billPayerId": "bp1", "siteId": "site", "name": "Test Payer", "phone": "+447000000000",
      "address": {"street": "1 St", "zip": "E1", "city": "L", "state": None, "country": "GB"},
      "email": "t@example.com", "accountNumber": "12345678", "sortCode": "000000", "note": "n",
      "externalId": None, "deletedAt": None,
      "accountDetails": {"accountName": "T", "accountNumber": "12345678", "sortCode": "000000", "iban": None,
                         "bic": None},
      "billingReference": "ref", "socialSecurityNumber": None, "tags": [{"id": "tag1"}],
      "invoiceRecipients": [{"contactId": "k1"}], "children": [{"childId": "c1"}]}


class FakeGql:
    def __init__(self, node, clear_on_update=()):
        self.node = copy.deepcopy(node)
        self.clear = clear_on_update
        self.updates = []

    def execute(self, query_path, variables, operation_name):
        if operation_name == "XeroBpRefUpdate":
            sent = variables["billPayers"][0]
            self.updates.append(sent)
            self.node["externalId"] = sent["externalId"]
            for f in self.clear:
                self.node[f] = None
            return {"data": {"billPayers": {"update": [{"billPayerId": sent["billPayerId"]}]}}}
        return {"data": {"billPayers": {"listBySiteIds": {"result": [{"billPayerId": "other"}, self.node],
                                                          "next": None}}}}


class FakeRest:
    def __init__(self, test_children=("c1",)):
        self.test = set(test_children)

    def get(self, path):
        child = path.split("/")[3]
        return {"child": {"isTestChild": child in self.test}}


def run(gql, rest=None, steps=("read",), confirm=False):
    out = []
    result = bp_ref.run(list(steps), confirm, "site", "bp1", gql, rest or FakeRest(), out=out.append)
    return result, "\n".join(out)


class GuardTests(unittest.TestCase):
    def test_read_writes_nothing_and_prints_no_values(self):
        gql = FakeGql(BP)
        _, text = run(gql)
        self.assertEqual(gql.updates, [])
        for value in ("12345678", "t@example.com", "Test Payer", "+447000000000"):
            self.assertNotIn(value, text)
        self.assertIn("accountNumber=set", text)

    def test_update_needs_confirm(self):
        with self.assertRaises(bp_ref.ProbeRefused):
            run(FakeGql(BP), steps=("echo",))

    def test_non_test_child_refused_before_any_write(self):
        node = dict(BP, children=[{"childId": "c1"}, {"childId": "real"}])
        gql = FakeGql(node)
        with self.assertRaises(bp_ref.ProbeRefused):
            run(gql, steps=("echo",), confirm=True)
        self.assertEqual(gql.updates, [])

    def test_childless_or_missing_bill_payer_refused(self):
        for node in (dict(BP, children=[]), dict(BP, billPayerId="nope"), dict(BP, deletedAt="2026-01-01")):
            gql = FakeGql(node)
            with self.subTest(node=node["billPayerId"]), self.assertRaises(bp_ref.ProbeRefused):
                run(gql, steps=("echo",), confirm=True)
            self.assertEqual(gql.updates, [])


class EchoTests(unittest.TestCase):
    def test_echo_sends_every_field_as_read_and_only_changes_the_code(self):
        gql = FakeGql(dict(BP, externalId="old"))
        result, text = run(gql, steps=("echo",), confirm=True)
        self.assertEqual(len(gql.updates), bp_ref.MAX_WRITES)
        sent = gql.updates[0]
        self.assertEqual(sent["externalId"], bp_ref.PROBE_REF)
        for f in ("name", "phone", "address", "email", "accountNumber", "sortCode", "note"):
            self.assertEqual(sent[f], BP[f], f)
        self.assertEqual(set(sent), {"billPayerId", "siteId", "name", "phone", "address", "email", "accountNumber",
                                     "sortCode", "note", "externalId"})
        self.assertTrue(result["set_ok"])
        self.assertIn("ECHO SAFE", text)
        for value in ("12345678", "t@example.com", "+447000000000"):
            self.assertNotIn(value, text)

    def test_null_fields_sent_as_null(self):
        gql = FakeGql(dict(BP, address=None, accountNumber=None))
        run(gql, steps=("echo",), confirm=True)
        self.assertIsNone(gql.updates[0]["address"])
        self.assertIn("accountNumber", gql.updates[0])
        self.assertIsNone(gql.updates[0]["accountNumber"])

    def test_fields_the_update_cannot_send_are_compared_too(self):
        gql = FakeGql(BP, clear_on_update=("accountDetails", "tags", "invoiceRecipients"))
        result, text = run(gql, steps=("echo",), confirm=True)
        for f in ("accountDetails", "tags", "invoiceRecipients"):
            self.assertEqual(result["after_echo"][f], "CLEARED", f)
        self.assertNotIn("accountDetails", gql.updates[0])
        self.assertNotIn("ECHO SAFE", text)

    def test_address_with_null_parts_passed_through(self):
        gql = FakeGql(dict(BP, address={"street": None, "zip": None, "city": "L", "state": None, "country": "GB"}))
        run(gql, steps=("echo",), confirm=True)
        self.assertEqual(gql.updates[0]["address"], {"street": None, "zip": None, "city": "L", "state": None,
                                                     "country": "GB"})

    def test_cleared_fields_reported(self):
        gql = FakeGql(BP, clear_on_update=("accountNumber", "email"))
        result, text = run(gql, steps=("echo",), confirm=True)
        self.assertEqual(result["after_echo"]["accountNumber"], "CLEARED")
        self.assertIn("WARNING", text)
        self.assertNotIn("ECHO SAFE", text)
        self.assertNotIn("12345678", text)


if __name__ == "__main__":
    unittest.main()
