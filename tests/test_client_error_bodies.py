"""Client errors never carry the response body in their message (it can hold names, emails, phones); the body
stays on `.body` for the callers that need it."""

import unittest
from unittest import mock

from core import client as gql_client
from core import rest_client

BODY = '{"data":{"billPayers":[{"name":"Jane Parent","email":"jane@example.com","phone":"07000000000"}]}}'


class Resp:
    def __init__(self, status):
        self.status_code = status
        self.text = BODY

    def json(self):
        raise ValueError


def config():
    return mock.Mock(graphql_url="https://example.invalid/graphql", rest_base_url="https://example.invalid/api")


def session():
    return mock.Mock(auth_headers=mock.Mock(return_value={}))


class ErrorBodyTests(unittest.TestCase):
    def check(self, exc):
        for secret in ("Jane", "jane@example.com", "07000000000"):
            self.assertNotIn(secret, str(exc))
        self.assertEqual(exc.body, BODY)

    def test_graphql_errors(self):
        c = gql_client.GraphQLClient(session=session(), config=config())
        for status in (403, 200):  # HTTP error, then a 200 whose body is not JSON
            with self.subTest(status=status), mock.patch.object(gql_client.requests, "post",
                                                                return_value=Resp(status)):
                with self.assertRaises(gql_client.GraphQLHTTPError) as cm:
                    c.execute(query_path=__file__, variables={}, operation_name="Op")
                self.check(cm.exception)
                self.assertIn(str(status), str(cm.exception))

    def test_rest_errors(self):
        c = rest_client.RestClient(session=session(), config=config())
        for status in (403, 200):
            with self.subTest(status=status), mock.patch.object(rest_client.requests, "request",
                                                                return_value=Resp(status)):
                with self.assertRaises(rest_client.RestHTTPError) as cm:
                    c.get("/v2/x")
                self.check(cm.exception)


if __name__ == "__main__":
    unittest.main()
