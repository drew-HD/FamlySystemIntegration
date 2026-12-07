"""Plan changes step 5 (read only): change of hours -> plan_update request, end-date groups checked. Fakes only."""

import unittest
from datetime import date
from types import SimpleNamespace

from actions.plan_change import reader
from actions.read_child_plans.runner import Plan, PlanPart, SessionBooking

CHILD = "11111111-2222-3333-4444-555555555555"
TODAY = date(2026, 12, 3)
CATALOGUE = {"institutions": {
    "HDCITY": {"non_funded": {"morning": "nf-am", "afternoon": "nf-pm", "full_day": "nf-day"},
               "funded": {"neither": {"morning": "f-am", "afternoon": "f-pm", "full_day": "f-day"}}},
    "HDWEST": {"non_funded": {"morning": "w-am", "afternoon": "w-pm", "full_day": "w-day"}},
}}
STAGES = {"s_ops": ("Operations", "Enrolled"), "s_adhoc": ("Ad Hoc", "Approved")}


def plan(*sessions, from_="2026-09-01", to=None, pid="p1"):
    bookings = [SessionBooking(session_id=s, day=d) for s, d in sessions]
    return Plan(id=pid, from_=from_, to=to, plan_parts=[PlanPart(session_bookings=bookings)])


def hours_deal(**over):
    deal = {"dealstage": "s_ops", "famly_childid": CHILD, "change_of_hours": "Yes",
            "change_of_hours_start_date": "2027-01-04", "change_of_hours_approval": "Yes",
            "monday__change_of_hours_": "Full Day", "tuesday__change_of_hours_": "Morning",
            "wednesday__change_of_hours_": "None", "thursday__change_of_hours_": "Afternoon",
            "friday__change_of_hours_": "None", "saturday__change_of_hours_": "None"}
    deal.update(over)
    return deal


class FakeHubSpot:
    def __init__(self, deal):
        self.deal, self.calls = deal, []

    def get_deal(self, deal_id, extra_properties=()):
        self.calls.append(("get_deal", deal_id, tuple(extra_properties)))
        return dict(self.deal)

    def stage_names(self):
        return STAGES


def run(deal, plans=(), catalogue=CATALOGUE):
    hubspot = FakeHubSpot(deal)
    out = reader.read_deal("777", hubspot, plans_reader=lambda cid: SimpleNamespace(plans=list(plans)),
                           catalogue=lambda: catalogue, today=TODAY)
    return out, {c["kind"]: c for c in out.get("changes", [])}


class ChangeOfHoursTests(unittest.TestCase):
    def test_new_days_mapped_through_the_plan_in_force_node(self):
        plans = [plan(("f-am", "MONDAY"), ("f-am", "TUESDAY"))]
        out, changes = run(hours_deal(), plans)
        coh = changes["change_of_hours"]
        self.assertEqual(coh["status"], "ok", coh)
        self.assertEqual(coh["data"]["catalogue_node"], "HDCITY/funded/neither")
        self.assertEqual(coh["request"]["effective_date"], "2027-01-04")
        self.assertEqual(coh["request"]["sessions"], [
            {"session_id": "f-day", "day": "MONDAY"}, {"session_id": "f-am", "day": "TUESDAY"},
            {"session_id": "f-pm", "day": "THURSDAY"}])
        self.assertEqual(changes["funding_reconfirmation"]["status"], "none")

    def test_not_asked_for_reads_no_plans(self):
        def boom(_):
            raise AssertionError("plans read")
        out = reader.read_deal("777", FakeHubSpot(hours_deal(change_of_hours="No")), plans_reader=boom,
                               catalogue=lambda: CATALOGUE, today=TODAY)
        self.assertEqual(out["changes"][0]["status"], "none")

    def test_input_errors_are_hard_and_read_no_plans(self):
        cases = {
            "start_date_past": {"change_of_hours_start_date": "2026-12-02"},
            "start_date_missing": {"change_of_hours_start_date": ""},
            "start_date_unreadable": {"change_of_hours_start_date": "next week"},
            "monday_unknown_value": {"monday__change_of_hours_": "Evening"},
            "friday_missing": {"friday__change_of_hours_": ""},
            "saturday_not_supported": {"saturday__change_of_hours_": "Morning"},
            "no_famly_childid": {"famly_childid": ""},
            "no_days_booked": {f"{d}__change_of_hours_": "None" for d in
                               ("monday", "tuesday", "wednesday", "thursday", "friday")},
        }
        for code, over in cases.items():
            with self.subTest(code):
                out = reader.read_deal("777", FakeHubSpot(hours_deal(**over)),
                                       plans_reader=lambda _: self.fail("plans read"),
                                       catalogue=lambda: CATALOGUE, today=TODAY)
                coh = out["changes"][0]
                self.assertEqual(coh["status"], "error")
                self.assertIn(code, coh["errors"])
                self.assertNotIn("request", coh)

    def test_epoch_millisecond_start_date(self):
        plans = [plan(("nf-am", "MONDAY"))]
        _, changes = run(hours_deal(change_of_hours_start_date="1798416000000"), plans)  # 2026-12-28 UTC
        self.assertEqual(changes["change_of_hours"]["request"]["effective_date"], "2026-12-28")

    def test_catalogue_never_guessed(self):
        both = {"institutions": {"A": {"non_funded": {"morning": "x-am"}},
                                 "B": {"non_funded": {"morning": "x-am", "full_day": "b-day"}}}}
        cases = [
            ("sessions_not_in_catalogue", [plan(("unknown", "MONDAY"))], CATALOGUE),
            ("sessions_not_in_catalogue", [plan(("nf-am", "MONDAY"), ("w-am", "TUESDAY"))], CATALOGUE),
            ("sessions_in_several_nodes", [plan(("x-am", "MONDAY"))], both),
            ("slot_not_in_catalogue", [plan(("x-am", "MONDAY"), ("b-day", "TUESDAY"))], both),
            ("plan_without_sessions", [plan()], CATALOGUE),
        ]
        for code, plans, catalogue in cases:
            with self.subTest(code):
                _, changes = run(hours_deal(), plans, catalogue)
                self.assertEqual(changes["change_of_hours"]["errors"], [code])
                self.assertNotIn("request", changes["change_of_hours"])

    def test_plan_in_force_on_the_change_date_is_used(self):
        old = plan(("nf-am", "MONDAY"), to="2027-01-01", pid="old")
        new = plan(("f-am", "MONDAY"), from_="2027-01-01", pid="new")
        _, changes = run(hours_deal(), [old, new])
        self.assertEqual(changes["change_of_hours"]["data"]["plan_in_force"], "new")
        _, changes = run(hours_deal(), [])
        self.assertEqual(changes["change_of_hours"]["errors"], ["no_plan_in_force"])

    def test_later_plans_get_the_new_days_through_their_own_node(self):
        now = plan(("nf-am", "MONDAY"), to="2027-04-01", pid="now")
        later = plan(("f-am", "MONDAY"), from_="2027-04-01", pid="later")       # e.g. funded once turning 3
        _, changes = run(hours_deal(), [later, now])
        coh = changes["change_of_hours"]
        self.assertEqual(coh["status"], "ok", coh)
        self.assertEqual(coh["request"]["sessions"][0], {"session_id": "nf-day", "day": "MONDAY"})
        self.assertEqual(coh["request"]["later"], [{"plan_id": "later", "sessions": [
            {"session_id": "f-day", "day": "MONDAY"}, {"session_id": "f-am", "day": "TUESDAY"},
            {"session_id": "f-pm", "day": "THURSDAY"}]}])
        self.assertEqual(coh["data"]["later_plans"], [{
            "plan_id": "later", "from": "2027-04-01", "catalogue_node": "HDCITY/funded/neither",
            "old_days": {"MONDAY": "morning", "TUESDAY": "none", "WEDNESDAY": "none", "THURSDAY": "none",
                         "FRIDAY": "none"}}])
        self.assertEqual(coh["data"]["old_days"]["MONDAY"], "morning")

    def test_a_later_plan_that_cannot_be_mapped_is_a_hard_error(self):
        now = plan(("nf-am", "MONDAY"), to="2027-04-01", pid="now")
        for later in (plan(("unknown", "MONDAY"), from_="2027-04-01", pid="later"),
                      plan(from_="2027-04-01", pid="later")):
            with self.subTest(later=later.plan_parts[0].session_bookings):
                _, changes = run(hours_deal(), [now, later])
                self.assertTrue(changes["change_of_hours"]["errors"])
                self.assertNotIn("request", changes["change_of_hours"])


class EndDateTests(unittest.TestCase):
    def deal(self, **over):
        deal = {"dealstage": "s_ops", "famly_childid": CHILD, "funding_reconfirmation_received": "Yes",
                "grace_period_end_date": "2027-03-31", "funding_reconfirmation_new_grace_period_end": "2027-08-31",
                "funding_reconfirmation_new_end_date": "2027-07-31",
                "funding_reconfirmation_approval": "Pending"}
        deal.update(over)
        return deal

    def test_extended_shortened_and_same(self):
        for new, status, note in (("2027-08-31", "ok", ["extended"]), ("2027-01-31", "ok", ["shortened"]),
                                  ("2027-03-31", "no_change", None)):
            with self.subTest(new):
                _, changes = run(self.deal(funding_reconfirmation_new_grace_period_end=new))
                fr = changes["funding_reconfirmation"]
                self.assertEqual(fr["status"], status)
                self.assertEqual(fr.get("notes"), note)
                self.assertEqual(fr["approval"], "Pending")
        _, changes = run(self.deal())
        self.assertEqual(changes["funding_reconfirmation"]["data"]["funding_reconfirmation_new_end_date"],
                         "2027-07-31")

    def test_missing_new_date_is_an_error_missing_current_is_a_note(self):
        _, changes = run(self.deal(funding_reconfirmation_new_grace_period_end=""))
        self.assertEqual(changes["funding_reconfirmation"]["errors"], ["new_end_date_missing"])
        _, changes = run({"dealstage": "s_ops", "advanced_fee_extension_requested": "Yes",
                          "advanced_fee_extension_new_end_date": "2027-06-30"})
        afe = changes["advanced_fee_extension"]
        self.assertEqual((afe["status"], afe["notes"]), ("ok", ["no_current_end_date"]))


class DealTests(unittest.TestCase):
    def test_adhoc_deal_refused(self):
        out, changes = run(hours_deal(dealstage="s_adhoc"), [plan(("f-am", "MONDAY"))])
        self.assertEqual(out["error"], "adhoc_deal")
        self.assertEqual(changes, {})

    def test_output_carries_no_names(self):
        deal = hours_deal(dealname="Alice Smith", child_first_name="Alice")
        out, _ = run(deal, [plan(("f-am", "MONDAY"))])
        self.assertNotIn("Alice", repr(out))


if __name__ == "__main__":
    unittest.main()
