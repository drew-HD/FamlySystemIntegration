import os
import unittest
from unittest import mock

from integrations import deal_owner

MAP = "111=U1, 222 = U2,bad,=U9,333="


class DealOwnerTests(unittest.TestCase):
    def setUp(self):
        deal_owner._cache.clear()

    def test_map_parsing_skips_malformed_items(self):
        self.assertEqual(deal_owner.owner_map(MAP), {"111": "U1", "222": "U2"})
        self.assertEqual(deal_owner.owner_map(""), {})

    def test_mapped_owner_is_cc_d_on_a_new_line(self):
        text = deal_owner.with_owner("Hello", "55", read=lambda d: "222", raw_map=MAP)
        self.assertEqual(text, "Hello\ncc <@U2>")

    def test_unmapped_or_missing_owner_leaves_text_unchanged(self):
        self.assertEqual(deal_owner.with_owner("Hi", "55", read=lambda d: "999", raw_map=MAP), "Hi")
        deal_owner._cache.clear()
        self.assertEqual(deal_owner.with_owner("Hi", "56", read=lambda d: None, raw_map=MAP), "Hi")

    def test_no_map_or_no_deal_never_reads_hubspot(self):
        read = mock.Mock(return_value="111")
        self.assertEqual(deal_owner.with_owner("Hi", "55", read=read, raw_map=""), "Hi")
        self.assertEqual(deal_owner.with_owner("Hi", None, read=read, raw_map=MAP), "Hi")
        read.assert_not_called()

    def test_hubspot_error_leaves_text_unchanged_and_is_not_cached(self):
        def boom(_deal):
            raise RuntimeError("down")
        self.assertEqual(deal_owner.with_owner("Hi", "55", read=boom, raw_map=MAP), "Hi")
        self.assertNotIn("55", deal_owner._cache)
        self.assertEqual(deal_owner.with_owner("Hi", "55", read=lambda d: "111", raw_map=MAP), "Hi\ncc <@U1>")

    def test_owner_is_cached_then_reread_after_expiry(self):
        read = mock.Mock(return_value="111")
        deal_owner.owner_id("55", read=read, now=lambda: 100.0)
        deal_owner.owner_id("55", read=read, now=lambda: 100.0 + deal_owner.CACHE_SECONDS - 1)
        self.assertEqual(read.call_count, 1)
        deal_owner.owner_id("55", read=read, now=lambda: 100.0 + deal_owner.CACHE_SECONDS + 1)
        self.assertEqual(read.call_count, 2)

    def test_without_a_hubspot_token_nothing_is_raised(self):
        with mock.patch.dict(os.environ, {"HUBSPOT_OWNER_SLACK": MAP, "HUBSPOT_TOKEN": ""}):
            self.assertEqual(deal_owner.with_owner("Hi", "57"), "Hi")


class NotifierTests(unittest.TestCase):
    """Each pipeline's SlackNotifier passes deal_id through to the cc line."""

    def setUp(self):
        deal_owner._cache.clear()
        for patch in (mock.patch.dict(os.environ, {"HUBSPOT_OWNER_SLACK": MAP}),
                      mock.patch.object(deal_owner, "_read_owner", return_value="111")):
            patch.start()
            self.addCleanup(patch.stop)

    def _check(self, module, slack_fn, call):
        with mock.patch.object(module.slack, slack_fn, return_value="ref") as post:
            call(module.SlackNotifier())
        return post.call_args.args[0]

    def test_onboard_adhoc_deposit_plan_change_notices_and_gates(self):
        from actions.adhoc import notifier as adhoc
        from actions.deposit import notifier as deposit
        from actions.onboard import notifier as onboard
        from actions.plan_change import notifier as plan_change
        for module in (onboard, adhoc, deposit, plan_change):
            self.assertEqual(self._check(module, "post_notice", lambda n: n.notice("T", deal_id="55")),
                             "T\ncc <@U1>", module.__name__)
            self.assertEqual(self._check(module, "post_notice", lambda n: n.notice("T")), "T")
        self.assertEqual(self._check(onboard, "post_onboard_gate",
                                     lambda n: n.gate("G", "j", "h", "n", deal_id="55")), "G\ncc <@U1>")
        self.assertEqual(self._check(adhoc, "post_adhoc_hold",
                                     lambda n: n.hold("H", "j", "n", deal_id="55")), "H\ncc <@U1>")
        self.assertEqual(self._check(deposit, "post_deposit_gate",
                                     lambda n: n.gate("G", "j", "n", deal_id="55")), "G\ncc <@U1>")
        self.assertEqual(self._check(plan_change, "post_plan_change_gate",
                                     lambda n: n.gate("G", "j", "n", deal_id="55")), "G\ncc <@U1>")


if __name__ == "__main__":
    unittest.main()
