"""Famly webhook probe: route, signature scheme detection, shapes-only recording, summary."""

import base64
import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import server
from actions.famly_webhook import probe

SECRET = "city-webhook-secret"
CHILD = "11111111-2222-3333-4444-555555555555"
BODY = {
    "type": "child.updated",
    "data": {"childId": CHILD, "firstName": "Alice", "lastName": "Smith", "birthday": "2023-04-05",
             "nationalId": "AB123456", "paid": "yes",
             "contacts": [{"contactId": "66666666-7777-8888-9999-000000000000",
                           "email": "parent@example.com", "phone": "07700900123"}]},
}
PII = ["Alice", "Smith", "2023-04-05", "AB123456", "parent@example.com", "07700900123", SECRET]


class ProbeRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for p in (mock.patch.dict("os.environ", {"FAMLY_WEBHOOK_SECRETS": f"City={SECRET}, west=w2"}),
                  mock.patch.object(probe, "REPORTS", self.tmp)):
            p.start()
            self.addCleanup(p.stop)
        self.client = server.app.test_client()
        self.raw = json.dumps(BODY).encode()

    def post(self, site="city", headers=None):
        return self.client.post(f"/famly/webhook/{site}", data=self.raw,
                                headers={"Content-Type": "application/json", **(headers or {})})

    def lines(self):
        return [json.loads(t) for f in self.tmp.glob("*.jsonl") for t in f.read_text().splitlines()]

    def test_unknown_site_is_404_and_nothing_recorded(self):
        self.assertEqual(self.post("shoreditch").status_code, 404)
        self.assertEqual(self.lines(), [])

    def test_known_site_200_and_records_ids_event_and_paths_only(self):
        sig = hmac.new(SECRET.encode(), self.raw, hashlib.sha256).hexdigest()
        with self.assertLogs("actions.famly_webhook.web", level="INFO") as logs:
            self.assertEqual(self.post(headers={"X-Famly-Signature": f"sha256={sig}"}).status_code, 200)
        (line,) = self.lines()
        self.assertEqual(line["site"], "city")
        self.assertEqual(line["event"], "child.updated")
        self.assertEqual(line["ids"]["data.childId"], CHILD)
        self.assertIn("data.contacts[].contactId", line["ids"])
        self.assertNotIn("data.nationalId", line["ids"])  # not UUID/number shaped
        self.assertIn("data.firstName:string", line["paths"])
        self.assertEqual(line["signature"], {"scheme": "hmac_sha256_hex", "header": "X-Famly-Signature"})
        dump = json.dumps(line) + "\n".join(logs.output)
        for value in PII:
            self.assertNotIn(value, dump)

    def test_record_failure_still_returns_200(self):
        with mock.patch.object(probe, "write", side_effect=OSError("disk")):
            self.assertEqual(self.post().status_code, 200)


class SignatureTests(unittest.TestCase):
    raw = b'{"type":"contact.updated"}'

    def test_each_scheme_detected(self):
        key = SECRET.encode()
        cases = {
            "hmac_sha256_hex": hmac.new(key, self.raw, hashlib.sha256).hexdigest(),
            "hmac_sha256_base64": base64.b64encode(hmac.new(key, self.raw, hashlib.sha256).digest()).decode(),
            "hmac_sha1_hex": hmac.new(key, self.raw, hashlib.sha1).hexdigest(),
            "plain_secret": SECRET,
        }
        for scheme, value in cases.items():
            with self.subTest(scheme):
                got = probe.signature_verdict({"X-Sig": value}, self.raw, SECRET)
                self.assertEqual(got, {"scheme": scheme, "header": "X-Sig"})

    def test_bearer_and_wrong_secret(self):
        self.assertEqual(probe.signature_verdict({"Authorization": f"Bearer {SECRET}"}, self.raw, SECRET)["scheme"],
                         "plain_secret")
        self.assertEqual(probe.signature_verdict({"X-Sig": "nope"}, self.raw, SECRET),
                         {"scheme": "no_match", "header": None})

    def test_load_secrets(self):
        self.assertEqual(probe.load_secrets(" City=a , west=b=c,bad,=x,y="), {"city": "a", "west": "b=c"})


class SummaryTests(unittest.TestCase):
    def test_summary_counts_events_and_schemes(self):
        tmp = Path(tempfile.mkdtemp())
        for raw in (b'{"type":"child.updated","childId":"1"}', b'{"type":"child.updated"}', b"not json"):
            probe.write(probe.record("city", {"X-Sig": "x"}, raw, SECRET), tmp)
        out = probe.summarise(tmp)
        city = out["sites"]["city"]
        self.assertEqual(city["requests"], 3)
        self.assertEqual(city["events"], {"child.updated": 2, "(none)": 1})
        self.assertEqual(city["schemes"], {"no_match via None": 3})
        self.assertIn("childId:string", city["paths"]["child.updated"])


if __name__ == "__main__":
    unittest.main()
