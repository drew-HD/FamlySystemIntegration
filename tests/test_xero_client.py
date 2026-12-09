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
