"""core/xero.py: per-company custom connection, read-only transport, retries, right-company check."""

import unittest
from unittest import mock

from core import xero

ENV = {"XERO_HDCITY_CLIENT_ID": "cid", "XERO_HDCITY_CLIENT_SECRET": "csecret"}


class Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body


class FakeSession:
    """GET replies come from `gets` in order; POST (token endpoint only) from `posts`."""

    def __init__(self, gets=(), posts=None):
        self.gets = list(gets)
        self.posts = list(posts) if posts is not None else None
        self.calls = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(("GET", url, headers))
        return self.gets.pop(0)

    def post(self, url, data=None, auth=None, headers=None, timeout=None):
        self.calls.append(("POST", url, data, auth))
        if self.posts is None:
            return token()
        return self.posts.pop(0)

    def __getattr__(self, name):  # put/patch/delete must never be reached
        raise AssertionError(f"session.{name} called")


def token(access="tok", scope="accounting.settings.read"):
    return Resp(200, {"access_token": access, "expires_in": 1800, "scope": scope})


CITY = [{"tenantId": "t-city", "tenantName": "HD City Ltd", "tenantType": "ORGANISATION"}]


class Base(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict("os.environ", ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = 1_000_000.0

    def client(self, session, site="HDCITY"):
        return xero.XeroClient(site, session=session, sleep=lambda s: None, clock=lambda: self.now)


class TokenTests(Base):
    def test_client_credentials_grant_with_site_secrets(self):
        s = FakeSession(gets=[Resp(200, CITY)])
        c = self.client(s)
        c.connections()
        post = s.calls[0]
        self.assertEqual(post[2], {"grant_type": "client_credentials"})
        self.assertEqual(post[3], ("cid", "csecret"))
        self.assertEqual(s.calls[1][2]["Authorization"], "Bearer tok")
        self.assertEqual(c.granted_scopes, "accounting.settings.read")

    def test_token_reused_until_near_expiry(self):
        s = FakeSession(gets=[Resp(200, [])] * 3)
        c = self.client(s)
        c.connections()
        self.now += 1000
        c.connections()
        self.now += 760  # inside the 60 s margin
        c.connections()
        self.assertEqual([x[0] for x in s.calls], ["POST", "GET", "GET", "POST", "GET"])

    def test_401_new_token_once_then_raises(self):
        s = FakeSession(gets=[Resp(401), Resp(401)])
        with self.assertRaises(xero.XeroError) as cm:
            self.client(s).connections()
        self.assertEqual(cm.exception.status_code, 401)
        self.assertEqual([x[0] for x in s.calls], ["POST", "GET", "POST", "GET"])

    def test_failed_token_hides_body(self):
        s = FakeSession(posts=[Resp(400, {"error": "invalid_client secret-ish"})])
        with self.assertRaises(xero.XeroError) as cm:
            self.client(s).connections()
        self.assertNotIn("invalid_client", str(cm.exception))

    def test_missing_settings_is_a_config_error(self):
        with self.assertRaises(xero.XeroConfigError) as cm:
            self.client(FakeSession(), site="HDWEST")
        self.assertIn("XERO_HDWEST_CLIENT_ID", str(cm.exception))


class TransportTests(Base):
    def test_429_retried_then_ok_and_tenant_header_sent(self):
        s = FakeSession(gets=[Resp(200, CITY), Resp(429, headers={"Retry-After": "2"}), Resp(200, {"Accounts": []})])
        self.assertEqual(self.client(s).accounts(), [])
        self.assertEqual(s.calls[-1][2]["xero-tenant-id"], "t-city")

    def test_error_never_carries_the_body(self):
        s = FakeSession(gets=[Resp(400, {"Message": "Jane Parent"})])
        with self.assertRaises(xero.XeroError) as cm:
            self.client(s).connections()
        self.assertNotIn("Jane", str(cm.exception))

    def test_client_has_no_write_methods(self):
        for name in ("post", "put", "patch", "delete"):
            self.assertFalse(hasattr(xero.XeroClient, name))


class RightCompanyTests(Base):
    def test_wrong_company_refused(self):
        s = FakeSession(gets=[Resp(200, [{"tenantId": "x", "tenantName": "HD Westminster Ltd"}])])
        with self.assertRaises(xero.XeroError) as cm:
            self.client(s).accounts()
        self.assertIn("expected 'HD City Ltd'", str(cm.exception))

    def test_more_than_one_company_refused(self):
        s = FakeSession(gets=[Resp(200, CITY + [{"tenantId": "y", "tenantName": "HD City Ltd"}])])
        with self.assertRaises(xero.XeroError):
            self.client(s).tenant_id()


if __name__ == "__main__":
    unittest.main()


INV = "/api.xro/2.0/Invoices"
ID = "/0b6b7705-4ea6-4dd3-b11a-38ecaf50f4ee"


class WriteGuardTests(Base):
    """Drew 2026-12-09: the tokens can write all of accounting; code allows only invoices and contacts, never
    sending. Every refusal must happen before the session is touched."""

    def ok(self, method, path, body):
        return xero.check_write(method, path, body)

    def refused(self, method, path, body):
        with self.assertRaises(xero.XeroWriteRefused):
            xero.check_write(method, path, body)

    def test_allowed_invoice_and_contact_writes(self):
        self.assertEqual(self.ok("POST", INV, {"Invoices": [{"Type": "ACCREC"}]}), "Invoices")
        self.assertEqual(self.ok("POST", INV + ID, {"Type": "ACCREC", "Status": "VOIDED"}), "Invoices")
        self.assertEqual(self.ok("PUT", "/api.xro/2.0/Contacts", {"Contacts": [{"Name": "x"}]}), "Contacts")
        self.assertEqual(self.ok("POST", "/api.xro/2.0/Contacts" + ID, {"Name": "x"}), "Contacts")

    def test_other_endpoints_refused(self):
        for ep in ("Payments", "CreditNotes", "BankTransactions", "ManualJournals", "Items", "Accounts",
                   "Overpayments", "Prepayments", "BatchPayments", "ContactGroups", "RepeatingInvoices"):
            self.refused("PUT", f"/api.xro/2.0/{ep}", {ep: [{}]})

    def test_sending_and_sub_resources_refused(self):
        for tail in ("/Email", "/OnlineInvoice", "/Attachments/a.pdf", "/History", "/RequestToPay"):
            self.refused("POST", INV + ID + tail, {"Type": "ACCREC"})
        self.refused("POST", INV + "?unitdp=4", {"Invoices": [{"Type": "ACCREC"}]})
        self.refused("POST", INV + "/../Payments", {"Invoices": [{"Type": "ACCREC"}]})
        self.refused("POST", "/api.xro/2.0/invoices", {"Invoices": [{"Type": "ACCREC"}]})

    def test_invoice_body_rules(self):
        self.refused("PUT", INV, {"Invoices": [{"Type": "ACCPAY"}]})          # a bill
        self.refused("PUT", INV, {"Invoices": [{}]})                           # no type
        self.refused("PUT", INV, {"Invoices": [{"Type": "ACCREC", "SentToContact": True}]})
        self.refused("PUT", INV, {"Invoices": [{"Type": "ACCREC"}, {"Type": "ACCREC", "Payments": []}]})
        self.refused("PUT", INV, {"Invoices": []})
        self.refused("PUT", INV, {"Invoices": [{"Type": "ACCREC"}], "Contacts": [{}]})
        self.refused("PUT", INV, [{"Type": "ACCREC"}])

    def test_delete_and_patch_refused(self):
        for method in ("DELETE", "PATCH", "GET"):
            self.refused(method, INV + ID, {"Type": "ACCREC"})

    def test_refused_write_never_reaches_session(self):
        s = FakeSession()
        c = self.client(s)
        with self.assertRaises(xero.XeroWriteRefused):
            c._write("POST", INV + ID + "/Email", {"Type": "ACCREC"}, "t")
        self.assertEqual(s.calls, [])

    def test_allowed_write_sent_once_no_retry(self):
        class S(FakeSession):
            def put(self, url, headers=None, json=None, timeout=None):
                self.calls.append(("PUT", url, headers))
                return Resp(500)
        s = S()
        with self.assertRaises(xero.XeroError):
            self.client(s)._write("PUT", INV, {"Invoices": [{"Type": "ACCREC"}]}, "t-city")
        self.assertEqual([x[0] for x in s.calls], ["POST", "PUT"])
        self.assertEqual(s.calls[1][2]["xero-tenant-id"], "t-city")


class WritePacingTests(Base):
    def putter(self, replies):
        class S(FakeSession):
            def put(self, url, headers=None, json=None, timeout=None):
                self.calls.append(("PUT", url, headers))
                return replies.pop(0)
        return S()

    def test_429_resent_after_retry_after_then_succeeds(self):
        s = self.putter([Resp(429, headers={"Retry-After": "7"}), Resp(200, {"Invoices": []})])
        slept = []
        c = xero.XeroClient("HDCITY", session=s, sleep=slept.append, clock=lambda: self.now)
        c._write("PUT", INV, {"Invoices": [{"Type": "ACCREC"}]}, "t-city")
        self.assertEqual([x[0] for x in s.calls], ["POST", "PUT", "PUT"])
        self.assertIn(7.0, slept)

    def test_429_gives_up_after_the_limit(self):
        s = self.putter([Resp(429) for _ in range(xero.WRITE_429_ATTEMPTS)])
        with self.assertRaises(xero.XeroError) as ctx:
            self.client(s)._write("PUT", INV, {"Invoices": [{"Type": "ACCREC"}]}, "t-city")
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(sum(1 for x in s.calls if x[0] == "PUT"), xero.WRITE_429_ATTEMPTS)

    def test_writes_are_paced(self):
        s = self.putter([Resp(200, {}), Resp(200, {})])
        slept = []
        c = xero.XeroClient("HDCITY", session=s, sleep=slept.append, clock=lambda: self.now)
        for _ in range(2):
            c._write("PUT", INV, {"Invoices": [{"Type": "ACCREC"}]}, "t-city")
        self.assertEqual(len(slept), 1)  # the clock stands still: one full interval before the 2nd write
        self.assertAlmostEqual(slept[0], xero.WRITE_INTERVAL_SECONDS, places=3)

    def test_400_keeps_xero_messages_off_the_error_text(self):
        body = {"Elements": [{"ValidationErrors": [{"Message": "Jane Smith is already assigned"}]}]}
        s = self.putter([Resp(400, body)])
        with self.assertRaises(xero.XeroError) as ctx:
            self.client(s)._write("PUT", INV, {"Invoices": [{"Type": "ACCREC"}]}, "t-city")
        self.assertEqual(ctx.exception.validation, ["Jane Smith is already assigned"])
        self.assertNotIn("Jane", str(ctx.exception))
        self.assertEqual(sum(1 for x in s.calls if x[0] == "PUT"), 1)  # a 400 is never resent


class ContactEmailGuardTests(unittest.TestCase):
    PATH = "/api.xro/2.0/Contacts"

    def test_contact_with_email_refused(self):
        for body in ({"Contacts": [{"Name": "x", "EmailAddress": "a@b.c"}]},
                     {"Name": "x", "ContactPersons": [{"EmailAddress": "a@b.c"}]},
                     {"Name": "x", "ContactPersons": [{"FirstName": "y", "IncludeInEmails": True}]},
                     {"Name": "x", "ContactPersons": ["a@b.c"]}):
            with self.subTest(body=body), self.assertRaises(xero.XeroWriteRefused):
                xero.check_write("POST", self.PATH, body)

    def test_key_case_does_not_bypass_the_guard(self):
        for path, body in ((self.PATH, {"contacts": [{"name": "x", "emailaddress": "a@b.c"}]}),
                           (self.PATH, {"Name": "x", "contactPersons": [{"emailAddress": "a@b.c"}]}),
                           (INV, {"invoices": [{"type": "ACCPAY"}]}),
                           (INV, {"Invoices": [{"Type": "ACCREC", "senttocontact": True}]}),
                           (INV, {"Invoices": [{"Type": "ACCREC", "payments": []}]})):
            with self.subTest(body=body), self.assertRaises(xero.XeroWriteRefused):
                xero.check_write("POST", path, body)

    def test_clearing_the_email_allowed(self):
        self.assertEqual(xero.check_write("POST", self.PATH + ID, {"Name": "x", "EmailAddress": ""}), "Contacts")


class ContactCallsTests(Base):
    def test_list_contacts_pages_until_short_page(self):
        full = {"Contacts": [{"ContactID": str(i)} for i in range(100)]}
        s = FakeSession(gets=[Resp(200, CITY), Resp(200, full), Resp(200, {"Contacts": [{"ContactID": "x"}]})])
        self.assertEqual(len(self.client(s).list_contacts()), 101)

    def test_save_contact_goes_through_the_guard(self):
        s = FakeSession(gets=[Resp(200, CITY)])
        with self.assertRaises(xero.XeroWriteRefused):
            self.client(s).save_contact({"Name": "x", "EmailAddress": "a@b.c"})
        self.assertEqual([c[0] for c in s.calls], ["POST", "GET"])  # token + connections only, no write
