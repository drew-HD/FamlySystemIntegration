"""famly-bill-payer-ref-probe: test-child-only guard, --confirm, minimal update body, CLEARED detection, restore."""

import copy
import unittest

from actions.xero_probe import bp_ref

BP = {"billPayerId": "bp1", "siteId": "site", "name": "Test Payer", "phone": "+447000000000",
      "address": {"street": "1 St", "zip": "E1", "city": "L", "state": None, "country": "GB"},
      "email": "t@example.com", "accountNumber": "12345678", "sortCode": "000000", "note": "n",
      "externalId": None, "deletedAt": None, "children": [{"childId": "c1"}]}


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
            run(FakeGql(BP), steps=("update",))

    def test_non_test_child_refused_before_any_write(self):
        node = dict(BP, children=[{"childId": "c1"}, {"childId": "real"}])
        gql = FakeGql(node)
        with self.assertRaises(bp_ref.ProbeRefused):
            run(gql, steps=("update",), confirm=True)
        self.assertEqual(gql.updates, [])

    def test_childless_or_missing_bill_payer_refused(self):
        for node in (dict(BP, children=[]), dict(BP, billPayerId="nope"), dict(BP, deletedAt="2026-01-01")):
            gql = FakeGql(node)
            with self.subTest(node=node["billPayerId"]), self.assertRaises(bp_ref.ProbeRefused):
                run(gql, steps=("update",), confirm=True)
            self.assertEqual(gql.updates, [])


class UpdateTests(unittest.TestCase):
    def test_minimal_body_then_restore(self):
        gql = FakeGql(dict(BP, externalId="old"))
        result, _ = run(gql, steps=("update",), confirm=True)
        self.assertEqual(len(gql.updates), bp_ref.MAX_WRITES)
        self.assertEqual(gql.updates[0], {"billPayerId": "bp1", "siteId": "site", "name": "Test Payer",
                                          "externalId": bp_ref.PROBE_REF})
        self.assertEqual(gql.updates[1]["externalId"], "old")
        self.assertTrue(result["set_ok"])
        self.assertTrue(result["restored"])
        self.assertEqual(set(result["after_set"].values()), {"same"})

    def test_cleared_fields_reported(self):
        gql = FakeGql(BP, clear_on_update=("accountNumber", "email"))
        result, text = run(gql, steps=("update",), confirm=True)
        self.assertEqual(result["after_set"]["accountNumber"], "CLEARED")
        self.assertEqual(result["after_set"]["email"], "CLEARED")
        self.assertEqual(result["after_set"]["phone"], "same")
        self.assertIn("WARNING", text)
        self.assertEqual(gql.updates[1]["externalId"], "")  # None before -> restored as empty
        self.assertIn("before: null", text)
        self.assertNotIn("12345678", text)

    def test_restore_runs_when_the_read_back_fails(self):
        gql = FakeGql(BP)
        real = gql.execute
        reads = []

        def flaky(query_path, variables, operation_name):
            if operation_name == "XeroBpRefRead":
                reads.append(1)
                if len(reads) == 2:  # the read right after the set
                    raise RuntimeError("network")
            return real(query_path, variables, operation_name)
        gql.execute = flaky
        with self.assertRaises(RuntimeError):
            run(gql, steps=("update",), confirm=True)
        self.assertEqual([u["externalId"] for u in gql.updates], [bp_ref.PROBE_REF, ""])


if __name__ == "__main__":
    unittest.main()
