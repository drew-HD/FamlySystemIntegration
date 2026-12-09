"""actions/xero_probe: account checks and the Famly invoice line tally (read-only probes)."""

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from actions.xero_probe import runner
from core.rest_client import RestHTTPError

GOOD = [{"Code": "1000", "Type": "REVENUE", "Status": "ACTIVE", "Name": "Fees"},
        {"Code": "1010", "Type": "REVENUE", "Status": "ACTIVE", "Name": "Ad hoc"},
        {"Code": "7000", "Type": "CURRLIAB", "Status": "ACTIVE", "Name": "Deposits"},
        {"Code": "7100", "Type": "CURRLIAB", "Status": "ACTIVE", "Name": "Advance"}]


class AccountTests(unittest.TestCase):
    def test_all_present_is_ok(self):
        self.assertEqual(runner.check_accounts(GOOD), [])

    def test_missing_archived_and_wrong_type_reported(self):
        accounts = [GOOD[0], dict(GOOD[1], Status="ARCHIVED"), dict(GOOD[2], Type="REVENUE")]
        problems = runner.check_accounts(accounts)
        self.assertEqual(len(problems), 3)
        self.assertTrue(any(p.startswith("7100: missing") for p in problems))


class FakeClient:
    def __init__(self, site, accounts=GOOD, error=None):
        self.site, self._accounts, self._error = site, accounts, error
        self.granted_scopes = "accounting.settings.read"

    def accounts(self):
        if self._error:
            raise self._error
        return self._accounts

    def tenant_id(self):
        return "t-" + self.site


class XeroProbeTests(unittest.TestCase):
    def test_one_site_failing_does_not_stop_the_others(self):
        def make(site):
            if site == "HDWEST":
                raise runner.xero.XeroConfigError("Xero settings missing: XERO_HDWEST_CLIENT_ID")
            return FakeClient(site, accounts=GOOD[:3] if site == "HDCW" else GOOD)
        out = []
        with mock.patch.object(runner, "_save"):
            result = runner.xero_probe(make, out=out.append)
        self.assertTrue(result["HDCITY"]["ok"])
        self.assertFalse(result["HDWEST"]["ok"])
        self.assertEqual(result["HDCW"]["problems"], ["7100: missing"])
        self.assertIn("granted scopes: accounting.settings.read", "\n".join(out))


def invoice(inv_id, day, lines, **extra):
    return dict({"id": inv_id, "type": "invoice", "status": 1, "date": day, "lines": lines}, **extra)


class FakeRest:
    def __init__(self, by_payer, site_wide=None):
        self.by_payer, self.site_wide = by_payer, site_wide

    def get(self, path, params=None):
        if "billPayerIds" not in params:
            if isinstance(self.site_wide, Exception):
                raise self.site_wide
            return self.site_wide
        body = self.by_payer[params["billPayerIds"]]
        if isinstance(body, Exception):
            raise body
        return body


class InvoiceTallyTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(runner, "REPORTS", Path(self.dir.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.dir.cleanup)

    def run_probe(self, rest, payers, **kw):
        out = []
        result = runner.famly_invoice_probe("HDCITY", rest, payers, "inst", since=date(2026, 11, 1),
                                            out=out.append, **kw)
        return result, "\n".join(out)

    def test_month_rules_spanning_and_multi_child(self):
        rest = FakeRest({
            "bp1": {"invoices": [
                invoice("i1", "2026-12-01", [{"type": "PLAN", "amount": 299, "childId": "c1",
                                              "from": "2027-01-01", "to": "2027-01-31"}]),
                invoice("i2", "2026-12-03", [{"type": "PLAN", "amount": 8, "childId": "c1",
                                              "from": "2026-12-07", "to": "2026-12-07"},
                                             {"type": "PURCHASE", "amount": 75, "childId": "c2"},
                                             {"type": "CUSTOM", "amount": -8, "childId": "c1", "from": "", "to": ""}]),
                invoice("old", "2026-10-01", [{"type": "PLAN", "amount": 1}]),  # before --since
            ]},
            "bp2": [invoice("i3", "2026-12-01", [{"type": "PLAN", "amount": 5, "from": "2026-12-20",
                                                  "to": "2027-01-10"}])],
        }, site_wide=RestHTTPError("x", 403, ""))
        result, text = self.run_probe(rest, ["bp2", "bp1", "bp1"])
        self.assertEqual(result["invoices"], 3)
        self.assertEqual(result["line_types"], {"PLAN": 3, "PURCHASE": 1, "CUSTOM": 1})
        self.assertIn("site-wide invoice listing (no billPayerIds): HTTP 403", text)
        self.assertIn("multi-child: 1", text)
        self.assertIn("line type PLAN: 3  spanning months: 1  negative: 0", text)
        self.assertIn("'later_month': 1", text)
        self.assertIn("'same_month': 2", text)
        self.assertIn("line type CUSTOM: 1  spanning months: 0  negative: 1", text)

    def test_unknown_shape_counted_and_limit_applied(self):
        rest = FakeRest({"a": {"weird": 1}, "b": {"invoices": [], "next": "cur"},
                         "c": RestHTTPError("x", 500, "")}, site_wide=[])
        _, text = self.run_probe(rest, ["a", "b", "c", "d"], limit=3)
        self.assertIn("PAGED responses (more not read, counts low): 1", text)
        self.assertIn("bill payer reads failed with HTTP 500: 1", text)
        self.assertIn("UNKNOWN response shape weird: 1", text)
        self.assertIn("3 of 4 bill payer(s) read", text)
        self.assertIn("site-wide invoice listing (no billPayerIds): 0 invoice(s)", text)


if __name__ == "__main__":
    unittest.main()
