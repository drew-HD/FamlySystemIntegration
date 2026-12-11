"""Deposit planner: amounts, installment dates and the invoice rule. Pure, no I/O.

    python -m unittest tests.test_deposit_planner -q
"""

import unittest
from datetime import date
from decimal import Decimal

from actions.deposit import planner as p


def split_deal(total="1500", first="750", later="375", pref="50 / 25 / 25"):
    return {"deposit_amount": total, "deposit_preference": pref,
            "n1st_deposit_installment_50": first, "n2nd_and_3rd_deposit_installments": later}


class AmountTests(unittest.TestCase):
    def test_full_payment_is_one_deposit_invoiced_today(self):
        out = p.plan({"deposit_amount": "1500", "deposit_preference": "Full Deposit Payment"},
                     date(2026, 11, 27), None)
        self.assertEqual(out, [p.Installment(1, Decimal("1500.00"), date(2026, 11, 27), date(2026, 11, 27))])

    def test_bad_amounts_hold_and_are_never_rounded(self):
        for value, code in (("", p.AMOUNT_MISSING), (None, p.AMOUNT_MISSING), ("abc", p.AMOUNT_INVALID),
                            ("0", p.AMOUNT_INVALID), ("-10", p.AMOUNT_INVALID), ("1500.005", p.AMOUNT_INVALID),
                            ("NaN", p.AMOUNT_INVALID), ("Infinity", p.AMOUNT_INVALID)):
            with self.subTest(value=value), self.assertRaises(p.Hold) as cm:
                p.plan({"deposit_amount": value, "deposit_preference": "Full Deposit Payment"},
                       date(2026, 11, 27), None)
            self.assertEqual(cm.exception.reason, code)

    def test_is_zero_only_for_exactly_nothing(self):
        for value, want in (("0", True), ("0.00", True), (" 0 ", True), ("-1", False), ("", False), (None, False),
                            ("0.001", False), ("0.01", False), ("abc", False), ("NaN", False)):
            with self.subTest(value=value):
                self.assertEqual(p.is_zero({"deposit_amount": value}), want)

    def test_preference_unknown_holds(self):
        with self.assertRaises(p.Hold) as cm:
            p.plan({"deposit_amount": "1500", "deposit_preference": "Monthly"}, date(2026, 11, 27), None)
        self.assertEqual(cm.exception.reason, p.PREFERENCE_UNKNOWN)

    def test_preference_missing_is_full_payment(self):
        for pref in ("", None, "   "):
            with self.subTest(pref=pref):
                out = p.plan({"deposit_amount": "1500", "deposit_preference": pref}, date(2026, 11, 27), None)
                self.assertEqual([(i.number, i.amount, i.on, i.invoice_on) for i in out],
                                 [(1, Decimal("1500.00"), date(2026, 11, 27), date(2026, 11, 27))])
                self.assertEqual(p.preference_of({"deposit_preference": pref}), (p.FULL, True))
        self.assertEqual(p.preference_of({"deposit_preference": "50 / 25 / 25"}), ("50 / 25 / 25", False))

    def test_split_worked_out_from_the_total_extra_penny_on_the_50(self):
        cases = {"1439.25": ("719.63", "359.81", "359.81"), "2056.75": ("1028.38", "514.19", "514.18"),
                 "1500": ("750.00", "375.00", "375.00"), "1500.01": ("750.01", "375.00", "375.00"),
                 "1500.02": ("750.01", "375.01", "375.00"), "1500.03": ("750.02", "375.01", "375.00"),
                 "0.04": ("0.02", "0.01", "0.01")}
        for total, want in cases.items():
            for blank in ("", None, "  "):
                with self.subTest(total=total, blank=blank):
                    out = p.plan(split_deal(total=total, first=blank, later=blank), date(2026, 11, 10),
                                 date(2027, 6, 1))
                    self.assertEqual([i.amount for i in out], [Decimal(w) for w in want])
                    self.assertEqual(p.total_of(out), Decimal(total).quantize(Decimal("0.01")))
                    self.assertEqual(p.split_amounts(Decimal(total)), [Decimal(w) for w in want])

    def test_the_deal_installment_fields_are_ignored(self):
        for first, later in (("750", "375"), ("700", "400"), ("1", ""), ("", "999"), ("abc", "-5")):
            with self.subTest(first=first, later=later):
                out = p.plan(split_deal(total="1439.25", first=first, later=later), date(2026, 11, 10),
                             date(2027, 6, 1))
                self.assertEqual([i.amount for i in out],
                                 [Decimal("719.63"), Decimal("359.81"), Decimal("359.81")])

    def test_a_total_too_small_to_split_holds(self):
        for total in ("0.01", "0.02", "0.03"):
            with self.subTest(total=total), self.assertRaises(p.Hold) as cm:
                p.plan(split_deal(total=total, first="", later=""), date(2026, 11, 10), date(2027, 6, 1))
            self.assertEqual(cm.exception.reason, p.AMOUNT_INVALID)

    def test_split_without_a_plan_start_holds(self):
        with self.assertRaises(p.Hold) as cm:
            p.plan(split_deal(), date(2026, 11, 10), None)
        self.assertEqual(cm.exception.reason, p.START_DATE_MISSING)


class DateTests(unittest.TestCase):
    def test_second_installment_needs_more_than_14_days(self):
        self.assertEqual(p.second_installment_date(date(2026, 11, 16)), date(2026, 12, 1))   # 15 days
        self.assertEqual(p.second_installment_date(date(2026, 11, 17)), date(2027, 1, 1))    # exactly 14
        self.assertEqual(p.second_installment_date(date(2026, 11, 30)), date(2027, 1, 1))

    def test_dates_cross_the_year_end(self):
        out = p.plan(split_deal(), date(2026, 12, 20), date(2027, 9, 1))
        self.assertEqual([i.on for i in out], [date(2026, 12, 20), date(2027, 2, 1), date(2027, 3, 1)])
        out = p.plan(split_deal(), date(2026, 11, 5), date(2027, 9, 1))
        self.assertEqual([i.on for i in out], [date(2026, 11, 5), date(2026, 12, 1), date(2027, 1, 1)])


class InvoiceRuleTests(unittest.TestCase):
    def test_later_installments_get_invoices_only_before_the_child_is_billed(self):
        run = date(2026, 11, 5)                        # installments 5 Nov, 1 Dec, 1 Jan
        cases = {
            date(2027, 3, 1): [run, date(2026, 12, 1), date(2027, 1, 1)],   # starts later: all invoiced
            date(2027, 1, 15): [run, date(2026, 12, 1), None],              # Jan run covers the 3rd
            date(2026, 12, 1): [run, None, None],                           # Dec run covers both
            date(2026, 12, 31): [run, None, None],
        }
        for start, expected in cases.items():
            with self.subTest(start=start):
                self.assertEqual([i.invoice_on for i in p.plan(split_deal(), run, start)], expected)


class InvoicePeriodTests(unittest.TestCase):
    def test_the_period_is_the_following_sunday(self):
        from actions.deposit.writes import following_sunday
        self.assertEqual(following_sunday(date(2026, 11, 27)), date(2026, 11, 29))   # Friday
        self.assertEqual(following_sunday(date(2026, 11, 29)), date(2026, 12, 6))    # Sunday -> next one
        self.assertEqual(following_sunday(date(2026, 12, 28)), date(2027, 1, 3))     # over the year end


if __name__ == "__main__":
    unittest.main()
