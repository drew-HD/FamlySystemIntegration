"""core/xero.py: read-only transport, token refresh under a lock, retries, exact-name tenant resolution."""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from core import xero

CFG = {"client_id": "cid", "client_secret": "csecret", "redirect_uri": "https://localhost/cb", "scopes": "x"}


class Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body


class FakeSession:
    """GET replies come from `gets` in order; POST (token endpoint only) from `posts`."""

    def __init__(self, gets=(), posts=()):
        self.gets, self.posts = list(gets), list(posts)
        self.calls = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(("GET", url, headers))
        return self.gets.pop(0)

    def post(self, url, data=None, headers=None, timeout=None):
        self.calls.append(("POST", url, data))
        return self.posts.pop(0)

    def __getattr__(self, name):  # put/patch/delete must never be reached
        raise AssertionError(f"session.{name} called")


def token(access="new-access", refresh="new-refresh"):
    return Resp(200, {"access_token": access, "refresh_token": refresh, "expires_in": 1800})


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = xero.TokenStore(Path(self.dir.name) / "xero_tokens.json")
        self.now = 1_000_000.0

    def tearDown(self):
        self.dir.cleanup()

    def seed(self, expires_in=1000):
        self.store.write({"access_token": "old-access", "refresh_token": "old-refresh",
                          "expires_at": self.now + expires_in})

    def client(self, session):
        return xero.XeroClient(store=self.store, session=session, cfg=CFG, sleep=lambda s: None,
                               clock=lambda: self.now)


class TokenTests(Base):
    def test_valid_token_used_without_refresh(self):
        self.seed()
        s = FakeSession(gets=[Resp(200, [])])
        self.client(s).connections()
        self.assertEqual([c[0] for c in s.calls], ["GET"])
        self.assertEqual(s.calls[0][2]["Authorization"], "Bearer old-access")

    def test_expired_token_refreshed_and_new_pair_stored_0600(self):
        self.seed(expires_in=10)  # inside the 60 s margin
        s = FakeSession(gets=[Resp(200, [])], posts=[token()])
        self.client(s).connections()
        self.assertEqual(s.calls[0][0], "POST")
        self.assertEqual(s.calls[0][2]["refresh_token"], "old-refresh")
        saved = json.loads(self.store.path.read_text())
        self.assertEqual(saved["refresh_token"], "new-refresh")
        self.assertEqual(stat.S_IMODE(os.stat(self.store.path).st_mode), 0o600)
        self.assertFalse(self.store.path.with_suffix(".json.tmp").exists())

    def test_stale_memory_token_uses_pair_another_process_stored(self):
        self.seed()
        s = FakeSession(gets=[Resp(200, []), Resp(200, [])])
        client = self.client(s)
        client.connections()
        self.store.write({"access_token": "other-access", "refresh_token": "other-refresh",
                          "expires_at": self.now + 5000})
        self.now += 990  # memory token now inside the margin; the file's pair is fresh
        client.connections()
        self.assertEqual([c[0] for c in s.calls], ["GET", "GET"])
        self.assertEqual(s.calls[1][2]["Authorization"], "Bearer other-access")

    def test_401_refreshes_once_then_raises(self):
        self.seed()
        s = FakeSession(gets=[Resp(401), Resp(401)], posts=[token()])
        with self.assertRaises(xero.XeroError) as cm:
            self.client(s).connections()
        self.assertEqual(cm.exception.status_code, 401)
        self.assertEqual([c[0] for c in s.calls], ["GET", "POST", "GET"])

    def test_failed_refresh_keeps_old_tokens_and_hides_body(self):
        self.seed(expires_in=0)
        s = FakeSession(posts=[Resp(400, {"error": "invalid_grant secret-ish"})])
        with self.assertRaises(xero.XeroError) as cm:
            self.client(s).connections()
        self.assertNotIn("invalid_grant", str(cm.exception))
        self.assertEqual(json.loads(self.store.path.read_text())["refresh_token"], "old-refresh")

    def test_no_token_file_is_a_config_error(self):
        with self.assertRaises(xero.XeroConfigError):
            self.client(FakeSession()).connections()


class TransportTests(Base):
    def test_429_retried_then_ok_and_tenant_header_sent(self):
        self.seed()
        s = FakeSession(gets=[Resp(429, headers={"Retry-After": "2"}), Resp(200, {"Accounts": []})])
        self.assertEqual(self.client(s).accounts("tenant-1"), [])
        self.assertEqual(s.calls[-1][2]["xero-tenant-id"], "tenant-1")

    def test_error_never_carries_the_body(self):
        self.seed()
        s = FakeSession(gets=[Resp(400, {"Message": "Jane Parent"})])
        with self.assertRaises(xero.XeroError) as cm:
            self.client(s).accounts("t")
        self.assertNotIn("Jane", str(cm.exception))

    def test_client_has_no_write_methods(self):
        for name in ("post", "put", "patch", "delete"):
            self.assertFalse(hasattr(xero.XeroClient, name))


class ResolveTests(unittest.TestCase):
    def conns(self, *pairs):
        return [{"tenantId": i, "tenantName": n, "tenantType": "ORGANISATION"} for i, n in pairs]

    def test_exact_names_resolve(self):
        got = xero.resolve_tenants(self.conns(("a", "HD City Ltd"), ("b", "HD Westminster Ltd"),
                                              ("c", "HD Southwark Ltd"), ("d", "Hatching Dragons Ltd")))
        self.assertEqual(got, {"HDCITY": "a", "HDWEST": "b", "HDCW": "c"})

    def test_missing_or_duplicate_org_refused(self):
        with self.assertRaises(xero.XeroError) as cm:
            xero.resolve_tenants(self.conns(("a", "HD City Ltd"), ("a2", "HD City Ltd"), ("b", "HD Westminster Ltd")))
        self.assertIn("HDCITY", str(cm.exception))
        self.assertIn("HDCW", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
