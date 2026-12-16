"""Funding reconfirmation and advanced fee extension (Drew 2026-12-16): extend.decide / propose / commit, the invoice
read, and the worker's routing. Fakes and made-up ids only."""

import copy
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from actions.plan_change import approval, extend, messages, reader, store
from actions.plan_change.worker import Worker
from actions.plan_update import editor as ed
from actions.plan_update import runner as plan_update
from actions.plan_update import store as update_store
from actions.read_child_plans.runner import parse_plan
from core.hubspot import HubSpotDealWriter
from tests.test_plan_change_approve import DEAL, STAGES, FakeHub, FakeNotifier, deal
from tests.test_plan_estimate import CHILD, list_call_plan

TODAY = date(2026, 12, 16)
LIVE = plan_update.Settings(mode="live", commit_enabled=True)
DRY = plan_update.Settings(mode="dry")
CATALOGUE = {"institutions": {"HDCITY": {"non_funded": {"full_day": "nf-day", "morning": "nf-am"},
                                         "funded": {"both": {"full_day": "f-day", "morning": "f-am"}}}}}
FUNDED = {"method": "ASSISTED", "hours": 15, "minutes": None, "fundingTypeIds": ["t1"], "maxFundedMinutes": 660}
ADV = {"title": "Advanced Fee Discount", "amount": 0.05, "ordering": 9, "isPercent": True, "period": "WEEKLY"}
SIBLING = {"title": "Sibling", "amount": 0.1, "ordering": 0, "isPercent": True, "period": "WEEKLY"}
BOOKED = {"title": "Five days", "amount": 0.02, "ordering": 8, "isPercent": True, "period": "WEEKLY"}
DEL = [{"id": "CanSavePlan"}, {"id": "CanDeletePlan"}]


def with_automatic(node):
    """What Famly returns: on a funded plan its own charges for each day are added to whatever is booked."""
    for part in node["planParts"]:
        part["productBookings"] = list(part.get("productBookings") or []) + [
            {"productId": "meals", "day": b["day"], "amount": 1, "isVirtual": True, "bookedPrice": 9.6}
            for b in part["sessionBookings"] if extend.is_funded(node)]
    return node


MEAL = {"productId": "meals", "day": "MONDAY", "amount": 1, "isVirtual": False}


def sent_products(famly):
    """Every product in every body sent to Famly (previews too)."""
    return [p for body in famly.bodies for part in body["planParts"] for p in part["productBookings"]]


def plan(pid, start, end, *, funded=False, adv=False, days=("MONDAY", "TUESDAY"), session=None, discounts=(),
         behaviors=DEL, adjustments=(), **part):
    node = list_call_plan(id=pid, **{"from": start}, to=end, behaviors=behaviors,
                          publicFundingSettings=dict(FUNDED) if funded else None,
                          monthlyEstimate=500.0 if funded else 1000.0)
    sid = session or ("f-day" if funded else "nf-day")
    node["planParts"][0].update({
        "sessionBookings": [{"sessionId": sid, "day": d, "fundable": funded, "start": None, "end": None}
                            for d in days],
        "discounts": [dict(d) for d in discounts] + ([dict(ADV)] if adv else []),
        "totalAdjustments": list(adjustments), **part})
    return parse_plan(with_automatic(node))


def invoice(*lines, status=1):
    return {"id": "i", "status": status, "lines": [{"type": t, "childId": c, "from": a, "to": b, "amount": 1}
                                                   for t, c, a, b in lines]}


def fees(start, end, **kw):
    return invoice(("PLAN", CHILD, start, end), **kw)


def funding_pair(end=None):
    """Funded to 31 Dec 2026, then not funded."""
    return [plan("plan-fund-01", "2026-09-01", "2027-01-01", funded=True),
            plan("plan-base-01", "2027-01-01", end, discounts=[BOOKED])]


def request(new="2027-08-31", current="2026-12-31", kind=extend.FUNDING):
    return extend.ExtendRequest(CHILD, kind, date.fromisoformat(current), date.fromisoformat(new))


class FakeFamly:
    """Plans kept as live Famly keeps them: a plan's start move or a new plan trims the plan before it, a plan's end
    stops at the next plan's start, and a saved plan gets a new id."""

    def __init__(self, plans, child_end=None, fail=(), join=True):
        self.nodes = [copy.deepcopy(p.raw) for p in plans]
        self.child_end, self.fail, self.join = child_end, set(fail), join
        self.calls, self.serial, self.bodies = [], 0, []
        self.price_changes = []          # [(first day, estimate)]: the plan's later pricing periods

    def states(self, body):
        """Famly's pricing periods of a plan (`to` inclusive)."""
        starts = [(body["from"], 640.1)] + [c for c in self.price_changes
                                            if c[0] > body["from"] and (not body["to"] or c[0] < body["to"])]
        ends = [a for a, _ in starts[1:]] + [body["to"]]
        return [{"from": a, "to": str(date.fromisoformat(b) - timedelta(days=1)) if b else None, "monthlyEstimate": m}
                for (a, m), b in zip(starts, ends)]

    def get(self, path, params=None):
        return {"child": {"localStartDate": "2026-09-01", "localEndDate": self.child_end}}

    def _new_id(self):
        self.serial += 1
        return f"plan-made-{self.serial:03d}"

    def _trim(self, node):
        for other in self.nodes:
            if other is not node and other["from"] < node["from"] and (not other["to"] or other["to"] > node["from"]):
                other["to"] = node["from"]

    def request(self, method, path, params=None, json_body=None):
        preview = (params or {}).get("preview") == "true"
        pid = path.rsplit("/", 1)[1]
        self.calls.append((method + (" preview" if preview else ""), pid))
        if not preview and method in self.fail:
            raise RuntimeError("boom")
        if method == "DELETE":
            self.nodes = [n for n in self.nodes if n["id"] != pid]
            return []
        self.bodies.append(copy.deepcopy(json_body["plan"]))
        body = with_automatic(copy.deepcopy(json_body["plan"]))
        later = sorted(n["from"] for n in self.nodes if n["id"] != pid and n["from"] > body["from"])
        if later and (not body["to"] or body["to"] > later[0]):
            body["to"] = later[0]
        if preview:
            return {"plan": body}
        node = next(n for n in self.nodes if n["id"] == pid)
        old_from = node["from"]
        node.update({"id": self._new_id(), "from": body["from"], "to": body["to"], "planParts": body["planParts"]})
        if self.join:
            for other in self.nodes:
                if other is not node and other["to"] == old_from:
                    other["to"] = body["from"]
        return {"plan": node}

    def post(self, path, params=None, json_body=None):
        preview = params["preview"] == "true"
        creates = len([c for c in self.calls if c[0] == "POST"])
        self.calls.append(("POST preview" if preview else "POST", json_body["plan"]["from"]))
        if not preview and ("POST" in self.fail or (creates == 1 and "POST2" in self.fail)):
            raise RuntimeError("boom")
        self.bodies.append(copy.deepcopy(json_body["plan"]))
        body = with_automatic(copy.deepcopy(json_body["plan"]))
        later = sorted(n["from"] for n in self.nodes if n["from"] > body["from"])
        if later and (not body["to"] or body["to"] > later[0]):
            body["to"] = later[0]
        node = {**body, "monthlyEstimate": 640.0, "behaviors": DEL, "planStates": self.states(body)}
        if not preview:
            node["id"] = self._new_id()
            self.nodes.append(node)
            self._trim(node)
        return {"plan": node}

    def reader(self, _child_id):
        return SimpleNamespace(plans=[parse_plan(copy.deepcopy(n)) for n in self.nodes])

    def writes(self):
        return [c for c in self.calls if "preview" not in c[0]]

    def layout(self):
        """[(from, to, funded, advanced)] earliest first."""
        return [(n["from"], n["to"], extend.funding_of(n) is not None,
                 any(d["title"] == ADV["title"] for d in n["planParts"][0]["discounts"]))
                for n in sorted(self.nodes, key=lambda n: n["from"])]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = mock.patch.dict(os.environ, {"PLAN_CHANGE_STORE_PATH": os.path.join(self.tmp.name, "pc.sqlite3"),
                                           "PLAN_UPDATE_STORE_PATH": os.path.join(self.tmp.name, "pu.sqlite3"),
                                           "PLAN_UPDATE_MODE": "dry"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.backups = Path(self.tmp.name) / "backups"
        self.invoices = []

    def kw(self, famly, today=TODAY):
        return {"rest": famly, "reader": famly.reader, "invoices": lambda *_: self.invoices,
                "catalogue": lambda: CATALOGUE, "today": today}

    def propose(self, famly, req=None, today=TODAY):
        return extend.propose(req or request(), settings=DRY, **self.kw(famly, today))

    def commit(self, famly, update_id, settings=LIVE, today=TODAY, confirm=True):
        return extend.commit(update_id, confirm=confirm, settings=settings, backup_dir=self.backups,
                             **self.kw(famly, today))

    def apply(self, famly, req=None, today=TODAY):
        p = self.propose(famly, req, today)
        self.assertEqual(famly.writes(), [])
        self.assertTrue(plan_update.approve(p.update_id, "U1"))
        return p, self.commit(famly, p.update_id, today=today)

    def assertApplied(self, outcome):
        self.assertEqual((outcome.status, outcome.detail), (update_store.COMMITTED, None))

    def assertHeld(self, code, plans, req=None, child_end=None, today=TODAY):
        famly = FakeFamly(plans, child_end)
        with self.assertRaises(extend.ExtendError) as caught:
            self.propose(famly, req, today)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(famly.writes(), [])
        self.assertIn(code, messages.HOLD_TEXT)


class NothingInvoicedTests(Base):
    def test_extend_moves_the_next_plans_start(self):
        famly = FakeFamly(funding_pair())
        p, out = self.apply(famly)
        self.assertApplied(out)
        self.assertEqual(p.decision["path"], extend.MOVE)
        self.assertEqual([c[0] for c in famly.writes()], ["PUT"])
        self.assertEqual(famly.layout(), [("2026-09-01", "2027-09-01", True, False),
                                          ("2027-09-01", None, False, False)])

    def test_the_next_plan_has_started_and_is_not_invoiced(self):
        famly = FakeFamly(funding_pair())
        _, out = self.apply(famly, today=date(2027, 1, 20))
        self.assertApplied(out)
        self.assertEqual(famly.layout()[0][1], "2027-09-01")

    def test_shorter_end_moves_the_start_earlier(self):
        plans = [plan("plan-fund-01", "2026-09-01", "2027-09-01", funded=True), plan("plan-base-01", "2027-09-01", None)]
        famly = FakeFamly(plans)
        _, out = self.apply(famly, request("2027-03-31", "2027-08-31"))
        self.assertApplied(out)
        self.assertEqual([s[:2] for s in famly.layout()], [("2026-09-01", "2027-04-01"), ("2027-04-01", None)])

    def test_to_the_actual_end_deletes_every_later_plan(self):
        plans = funding_pair("2027-05-01") + [plan("plan-base-02", "2027-05-01", "2027-09-01")]
        for new in ("2027-08-31", "2027-10-31"):                 # at the actual end, and past it (clipped)
            for today in (TODAY, date(2027, 1, 20)):             # the ending plan may already have ended
                with self.subTest(new=new, today=today):
                    famly = FakeFamly(plans, child_end="2027-08-31")
                    p, out = self.apply(famly, request(new), today)
                    self.assertApplied(out)
                    self.assertEqual(p.decision["deleteIds"], ["plan-base-01", "plan-base-02"])
                    self.assertEqual([c[0] for c in famly.writes()], ["DELETE", "DELETE", "PUT"])
                    self.assertEqual(famly.layout(), [("2026-09-01", "2027-09-01", True, False)])
                    self.assertTrue((self.backups / CHILD / "plan-base-01.json").exists())
                    self.assertEqual(any("actual end" in n for n in p.notes), new == "2027-10-31")

    def test_child_end_with_open_plans(self):
        famly = FakeFamly(funding_pair(), child_end="2027-08-31")
        _, out = self.apply(famly)
        self.assertApplied(out)
        self.assertEqual(famly.layout(), [("2026-09-01", "2027-09-01", True, False)])


class InvoicedTests(Base):
    def setUp(self):
        super().setUp()
        self.invoices = [fees("2027-01-01", "2027-01-31"), fees("2027-02-01", "2027-02-28")]

    def test_drews_example_the_copy_starts_on_the_first_month_not_invoiced(self):
        famly = FakeFamly(funding_pair())
        p, out = self.apply(famly, today=date(2027, 2, 10))
        self.assertApplied(out)
        self.assertEqual(p.decision["copyFrom"], "2027-03-01")
        self.assertEqual(famly.layout(), [("2026-09-01", "2027-01-01", True, False),
                                          ("2027-01-01", "2027-03-01", False, False),
                                          ("2027-03-01", "2027-09-01", True, False),
                                          ("2027-09-01", None, False, False)])
        made = [n for n in famly.nodes if n["from"] == "2027-03-01"][0]
        self.assertEqual(made["publicFundingSettings"], FUNDED)
        self.assertEqual({b["sessionId"] for b in made["planParts"][0]["sessionBookings"]}, {"f-day"})

    def test_invoices_decide_even_before_the_old_end_date(self):
        self.invoices = [fees("2027-01-01", "2027-01-31")]
        p = self.propose(FakeFamly(funding_pair()))              # 16 December: January is already invoiced
        self.assertEqual((p.decision["path"], p.decision["copyFrom"]), (extend.COPY, "2027-02-01"))

    def test_to_the_actual_end_keeps_the_invoiced_plan(self):
        plans = funding_pair("2027-05-01") + [plan("plan-base-02", "2027-05-01", "2027-09-01")]
        famly = FakeFamly(plans, child_end="2027-08-31")
        p, out = self.apply(famly)
        self.assertApplied(out)
        self.assertEqual(p.decision["deleteIds"], ["plan-base-02"])
        self.assertEqual([c[0] for c in famly.writes()], ["DELETE", "POST"])
        self.assertEqual([s[:3] for s in famly.layout()], [("2026-09-01", "2027-01-01", True),
                                                           ("2027-01-01", "2027-03-01", False),
                                                           ("2027-03-01", "2027-09-01", True)])

    def test_later_plans_past_the_next_one_are_left_alone(self):
        later = plan("plan-base-02", "2028-01-01", None, days=("FRIDAY",))
        famly = FakeFamly(funding_pair("2028-01-01") + [later])
        _, out = self.apply(famly)
        self.assertApplied(out)
        self.assertEqual([s[:2] for s in famly.layout()][-2:], [("2027-09-01", "2028-01-01"), ("2028-01-01", None)])

    def test_december_line_rolls_into_the_next_year(self):
        self.assertEqual(extend._next_month(date(2027, 12, 31)), date(2028, 1, 1))

    def test_holds(self):
        self.assertHeld("extension_all_invoiced", funding_pair(), request("2027-02-28"))
        self.assertHeld("extension_all_invoiced", funding_pair("2027-03-01"), request("2027-02-28"))
        plans = [plan("plan-fund-01", "2026-09-01", "2027-09-01", funded=True), plan("plan-base-01", "2027-09-01", None)]
        self.assertHeld("shorter_end_invoiced", plans, request("2027-01-31", "2027-08-31"))

    def test_adjustments_are_dropped_and_said(self):
        plans = funding_pair()
        plans[0] = plan("plan-fund-01", "2026-09-01", "2027-01-01", funded=True,
                        adjustments=[{"pricingGroupId": "pg", "adjustment": 0.02}])
        p = self.propose(FakeFamly(plans))
        self.assertIn("Rounding", p.notes[0])
        body = update_store.get(p.update_id).body["creates"][0]["plan"]
        self.assertEqual(body["planParts"][0]["totalAdjustments"], [])


class InvoiceReadTests(unittest.TestCase):
    SINCE = date(2027, 1, 1)

    def through(self, *invoices):
        return extend.invoiced_through(list(invoices), CHILD, self.SINCE)

    def test_only_open_plan_lines_of_this_child_count(self):
        self.assertIsNone(self.through(
            fees("2026-12-01", "2026-12-31"), fees("2027-01-01", "2027-01-31", status=2),
            fees("2027-01-01", "2027-01-31", status=3), invoice(("PLAN", "other-child", "2027-01-01", "2027-01-31")),
            invoice(("PURCHASE", CHILD, "2027-01-05", "2027-01-05"), ("CUSTOM", None, None, None))))
        self.assertEqual(self.through(fees("2027-02-01", "2027-02-28"), fees("2027-01-01", "2027-01-31")),
                         date(2027, 2, 28))

    def test_anything_unclear_raises(self):
        for bad in (fees("2027-01-01", "2027-01-31", status=9), fees(None, "2027-01-31"), fees("2027-01-31", "2027-01-01"),
                    invoice(("PLAN", None, "2027-01-01", "2027-01-31")), {"status": 1}):
            with self.subTest(bad), self.assertRaises(extend.ExtendError):
                self.through(bad)

    def test_every_site_and_payer_is_read_or_it_raises(self):
        class Rest:
            def get(self, path, params=None):
                return {"invoices": [{"id": params["billPayerIds"], "status": 1, "lines": []}]}

        payer = lambda pid, *kids: SimpleNamespace(id=pid, children={k: 0 for k in kids})  # noqa: E731
        sites = {"s1": [payer("bp1", CHILD), payer("bp2", "x")], "s2": [payer("bp3", CHILD)]}
        reads = SimpleNamespace(site_ids=lambda: list(sites), bill_payers=lambda s: sites[s])
        self.assertEqual({i["id"] for i in extend.read_child_invoices(CHILD, Rest(), reads)}, {"bp1", "bp3"})
        for change, code in (({"s2": None}, "invoices_unreadable"), ({"s1": [], "s2": []}, "bill_payer_missing")):
            with self.subTest(code), mock.patch.dict(sites, change), self.assertRaises(extend.ExtendError) as caught:
                extend.read_child_invoices(CHILD, Rest(), reads)
            self.assertEqual(caught.exception.code, code)


class HoldTests(Base):
    def test_dates_and_shape(self):
        fund, base = funding_pair()
        self.assertHeld("end_date_unchanged", [fund, base], request("2026-12-31"))
        self.assertHeld("new_end_past", [fund, base], today=date(2027, 9, 1))
        self.assertHeld("end_date_differs", [fund, base], request(current="2026-11-30"))
        self.assertHeld("end_date_differs", [fund, plan("plan-base-01", "2027-02-01", None)])
        self.assertHeld("no_next_plan", [fund])
        self.assertHeld("plans_not_joined", funding_pair("2027-05-01") + [plan("plan-base-02", "2027-06-01", None)])
        self.assertHeld("passes_another_plan", funding_pair("2027-05-01") + [plan("plan-base-02", "2027-05-01", None)])
        self.assertHeld("passes_another_plan", funding_pair("2027-09-01") + [plan("plan-base-02", "2027-09-01", None)])
        self.assertHeld("actual_end_unclear", funding_pair("2027-07-01"), child_end="2027-08-31")
        plans = [plan("plan-fund-01", "2026-09-01", "2027-09-01", funded=True), plan("plan-base-01", "2027-09-01", None)]
        self.assertHeld("child_ends_before", plans, request("2027-01-10", "2027-08-31"), child_end="2027-01-05")
        plans[0] = plan("plan-fund-01", "2027-02-01", "2027-09-01", funded=True)      # would swallow the funded plan
        self.assertHeld("shorter_end_refused", plans, request("2027-01-15", "2027-08-31"))

    def test_plans_must_differ_only_in_the_funding(self):
        fund, base = funding_pair()
        cases = {
            "plans_differ": [
                (fund, plan("plan-base-01", "2027-01-01", None, days=("MONDAY",))),
                (fund, plan("plan-base-01", "2027-01-01", None, session="nf-am")),
                (fund, plan("plan-base-01", "2027-01-01", None, discounts=[SIBLING])),
                (fund, plan("plan-base-01", "2027-01-01", None, adv=True)),
                (fund, plan("plan-base-01", "2027-01-01", None, termTimeOnly=True)),
            ],
            "not_the_funded_end": [(fund, plan("plan-base-01", "2027-01-01", None, funded=True)),
                                   (plan("plan-fund-01", "2026-09-01", "2027-01-01"), base)],
            "sessions_not_in_catalogue": [(fund, plan("plan-base-01", "2027-01-01", None, session="unknown"))],
        }
        for code, pairs in cases.items():
            for pair in pairs:
                with self.subTest(code):
                    self.assertHeld(code, list(pair))

    def test_rules_billing_and_times_must_match_too(self):
        fund, base = funding_pair()
        node = copy.deepcopy(base.raw)
        node["ruleGroupId"] = "rule-2"
        times = copy.deepcopy(base.raw)
        times["planParts"][0]["sessionBookings"][0]["start"] = "09:00"
        for other in (parse_plan(node), parse_plan(times),
                      plan("plan-base-01", "2027-01-01", None, billing={"id": "ANNUALIZED_V2", "weeksOfCare": 38,
                                                                        "invoices": 12})):
            with self.subTest(other.raw["ruleGroupId"]):
                self.assertHeld("plans_differ", [fund, other])

    def test_an_extension_never_shortens_the_ending_plan(self):
        self.invoices = [fees("2026-12-01", "2026-12-31")]
        for end in ("2026-12-20", "2026-12-31"):
            self.assertHeld("child_ends_before", funding_pair(), child_end=end)

    def test_a_gap_between_invoiced_months_holds(self):
        self.invoices = [fees("2027-01-01", "2027-01-31"), fees("2027-02-01", "2027-02-28", status=2),
                         fees("2027-03-01", "2027-03-31")]
        self.assertHeld("invoices_gap", funding_pair())
        self.invoices = self.invoices[2:]                        # the first month missing
        self.assertHeld("invoices_gap", funding_pair())
        self.invoices = [fees("2027-01-01", "2027-03-31")]       # one line over three months is no gap
        self.assertEqual(self.propose(FakeFamly(funding_pair())).decision["copyFrom"], "2027-04-01")

    def test_started_plan_without_an_invoice_is_warned_about(self):
        self.assertIn("no Famly invoice", self.propose(FakeFamly(funding_pair()), today=date(2027, 1, 20)).warnings[0])
        self.assertEqual(self.propose(FakeFamly(funding_pair())).warnings, [])

    def test_months_billed_in_xero_before_famly_are_never_assumed_uninvoiced(self):
        plans = [plan("plan-fund-01", "2026-06-01", "2026-12-01", funded=True), plan("plan-base-01", "2026-12-01", None)]
        self.assertHeld("invoices_before_famly", plans, request(current="2026-11-30"))
        self.invoices = [fees("2027-01-01", "2027-01-31")]       # Famly has billed on: the copy starts after that
        p = self.propose(FakeFamly(plans), request(current="2026-11-30"))
        self.assertEqual(p.decision["copyFrom"], "2027-02-01")

    def test_unreadable_reads_hold(self):
        famly = FakeFamly(funding_pair())
        def boom(*_):
            raise RuntimeError("x")
        with self.assertRaises(extend.ExtendError) as caught:
            extend.propose(request(), settings=DRY, **{**self.kw(famly), "invoices": boom})
        self.assertEqual(caught.exception.code, "invoices_unreadable")


def advanced_pair(end=None, rate=0.1, **kw):
    """10% advanced fee to 31 Dec 2026, then without it."""
    first = plan("plan-adv-001", "2026-09-01", "2027-01-01", adv=True, **kw)
    first.raw["planParts"][0]["discounts"][-1]["amount"] = rate
    return [parse_plan(first.raw), plan("plan-next-01", "2027-01-01", end, **kw)]


class AdvancedTests(Base):
    REQ = staticmethod(lambda new="2027-06-30", current="2026-12-31": request(new, current, kind=extend.ADVANCED))

    def rates(self, famly):
        """[(from, to, advanced fee rate or None)] earliest first."""
        return [(n["from"], n["to"], next((d["amount"] for d in n["planParts"][0]["discounts"]
                                           if d["title"] == ADV["title"]), None))
                for n in sorted(famly.nodes, key=lambda n: n["from"])]

    def test_a_new_plan_at_the_new_rate_and_the_old_plan_keeps_its_own(self):
        for new, months, rate in (("2027-03-31", 3, 0.025), ("2027-06-30", 6, 0.05), ("2027-09-30", 9, 0.075),
                                  ("2027-12-31", 12, 0.1)):
            with self.subTest(months):
                famly = FakeFamly(advanced_pair(funded=True, discounts=[SIBLING]))
                p, out = self.apply(famly, self.REQ(new))
                self.assertApplied(out)
                stop = str(date.fromisoformat(new) + timedelta(days=1))
                self.assertEqual(self.rates(famly), [("2026-09-01", "2027-01-01", 0.1), ("2027-01-01", stop, rate),
                                                     (stop, None, None)])
                self.assertEqual([c[0] for c in famly.writes()], ["PUT", "POST"])
                made = next(n for n in famly.nodes if n["from"] == "2027-01-01")
                self.assertIn(SIBLING["amount"], [d["amount"] for d in made["planParts"][0]["discounts"]])
                self.assertTrue(extend.funding_of(made))
                self.assertEqual((p.decision["months"], len(p.months)), (months, months))
                self.assertEqual(extend.months_total(p.months), round(640.1 * months, 2))

    def test_invoiced_months_do_not_count_towards_the_rate(self):
        self.invoices = [fees("2027-01-01", "2027-01-31")]
        famly = FakeFamly(advanced_pair())
        p, out = self.apply(famly, self.REQ("2027-07-31"))
        self.assertApplied(out)
        self.assertEqual(self.rates(famly), [("2026-09-01", "2027-01-01", 0.1), ("2027-01-01", "2027-02-01", None),
                                             ("2027-02-01", "2027-08-01", 0.05), ("2027-08-01", None, None)])
        self.assertEqual([m for m, _ in p.months], [f"2027-{n:02d}" for n in range(2, 8)])
        self.assertHeld("advance_months_no_rate", advanced_pair(), self.REQ())      # 6 asked for, 5 left to pay

    def test_to_the_actual_end_the_new_plan_replaces_the_later_ones(self):
        famly = FakeFamly(advanced_pair("2027-04-01") + [plan("plan-last-01", "2027-04-01", "2027-07-01")], "2027-06-30")
        p, out = self.apply(famly, self.REQ("2027-06-30"))
        self.assertApplied(out)
        self.assertEqual(self.rates(famly), [("2026-09-01", "2027-01-01", 0.1), ("2027-01-01", "2027-07-01", 0.05)])
        self.assertEqual([c[0] for c in famly.writes()], ["DELETE", "DELETE", "POST"])
        # Famly can only preview up to the plan still there: no total is given rather than a wrong one.
        self.assertIsNone(extend.months_total(p.months))
        saved = extend.saved_advance(p.update_id, famly.reader)
        self.assertEqual(extend.months_total(saved.months), 3840.6)
        self.assertIn("No total yet", messages.extend_gate_text("Ann", DEAL, self.REQ(), p))
        self.assertIn("not known when the extension was approved", messages.advance_invoice_text("Ann", DEAL, saved))

    def test_an_approval_from_before_the_new_plan_rule_is_refused(self):
        famly = FakeFamly(advanced_pair())
        p = self.propose(famly, self.REQ())
        row = update_store.get(p.update_id)
        for key in ("advanceFrom", "advanceTo", "months", "rate", "oldRate"):
            del row.body["decision"][key]
        row.body["creates"] = []
        with mock.patch.object(update_store, "get", side_effect=lambda _id: row):
            row.status = update_store.APPROVED
            with self.assertRaises(plan_update.PlanUpdateRefused):
                self.commit(famly, p.update_id)
        self.assertEqual(famly.writes(), [])

    def test_invoiced_and_to_the_actual_end(self):
        self.invoices = [fees("2027-01-01", "2027-01-31")]
        famly = FakeFamly(advanced_pair("2027-05-01"), "2027-04-30")
        _, out = self.apply(famly, self.REQ("2027-04-30"))
        self.assertApplied(out)
        self.assertEqual(self.rates(famly), [("2026-09-01", "2027-01-01", 0.1), ("2027-01-01", "2027-02-01", None),
                                             ("2027-02-01", "2027-05-01", 0.025)])

    def test_holds(self):
        self.assertHeld("advance_months_no_rate", advanced_pair(), self.REQ("2027-08-31"))
        self.assertHeld("advance_not_whole_months", advanced_pair(), self.REQ("2027-06-29"))
        self.assertHeld("advance_not_whole_months", advanced_pair("2027-05-20"), self.REQ(), child_end="2027-05-19")
        self.assertHeld("advance_shorter", advanced_pair(), self.REQ("2026-12-30"))
        self.assertHeld("not_the_advanced_end", funding_pair(), self.REQ())
        for rate in (0, 5, "0.1", None, True):
            self.assertHeld("advance_discount_unclear", advanced_pair(rate=rate), self.REQ())
        fixed = advanced_pair()
        fixed[0].raw["planParts"][0]["discounts"][-1]["isPercent"] = False
        self.assertHeld("advance_discount_unclear", fixed, self.REQ())
        mid = [plan("plan-adv-001", "2026-09-01", "2027-01-11", adv=True), plan("plan-next-01", "2027-01-11", None)]
        self.assertHeld("advance_not_whole_months", mid, self.REQ("2027-07-10", "2027-01-10"))

    def test_reaching_the_end_never_extends_the_funding_too(self):
        plans = advanced_pair("2027-05-01", funded=True) + [plan("plan-last-01", "2027-05-01", "2027-07-01",
                                                                  session="f-day")]
        self.assertHeld("plans_differ", plans, self.REQ(), child_end="2027-06-30")

    def test_a_failure_after_the_first_write_stops_with_its_own_code(self):
        for pair, writes in ((advanced_pair(), ["PUT", "POST"]), (advanced_pair("2027-07-01"), ["DELETE", "POST"])):
            famly = FakeFamly(pair, fail=["POST"])
            _, out = self.apply(famly, self.REQ())
            self.assertEqual((out.status, out.detail), (update_store.NEEDS_ATTENTION, "end_advance_failed"))
            self.assertEqual([c[0] for c in famly.writes()], writes)
        famly = FakeFamly(advanced_pair(), fail=["PUT"])
        self.assertEqual(self.apply(famly, self.REQ())[1].detail, "end_move_failed")
        self.assertEqual(len(famly.writes()), 1)

    def test_months_follow_a_price_change_and_are_never_guessed(self):
        famly = FakeFamly(advanced_pair())
        famly.price_changes = [("2027-03-01", 500.0)]
        p = self.propose(famly, self.REQ())
        self.assertEqual([a for _, a in p.months], [640.1, 640.1, 500.0, 500.0, 500.0, 500.0])
        self.assertEqual(extend.months_total(p.months), 3280.2)
        famly.price_changes = [("2027-03-15", 500.0)]         # inside a month: no single estimate for March
        p = self.propose(famly, self.REQ())
        self.assertEqual(p.months[2], ["2027-03", None])
        self.assertIsNone(extend.months_total(p.months))
        self.assertIn("No total", "\n".join(messages.month_lines(p.months)))
        self.assertIsNone(extend.months_total([]))


class FundedProductTests(Base):
    """A funded plan is never sent with products: Famly adds its own, and would charge them twice."""

    def run_all(self, pair, kind, new, invoices=(), child_end=None):
        self.invoices = list(invoices)
        famly = FakeFamly(pair, child_end)
        p, out = self.apply(famly, request(new, kind=kind))
        self.assertApplied(out)
        self.assertFalse([n for n in famly.nodes if extend.products_on_funded(n)])
        return famly, p

    def test_no_path_books_the_automatic_products(self):
        jan = [fees("2027-01-01", "2027-01-31")]
        for kind, pair, new in ((extend.FUNDING, funding_pair, "2027-08-31"),
                                (extend.ADVANCED, lambda end=None: advanced_pair(end, funded=True), "2027-06-30")):
            for invoices in ([], jan):
                for end in (None, "2027-09-01" if kind == extend.FUNDING else "2027-07-01"):
                    with self.subTest(kind=kind, invoiced=bool(invoices), end=end):
                        if kind == extend.ADVANCED and invoices:
                            new, end = "2027-07-31", end and "2027-08-01"
                        famly, _ = self.run_all(pair(end), kind, new, invoices)
                        self.assertEqual(sent_products(famly), [])
                        self.assertTrue(famly.bodies)

    def test_booked_products_stay_on_a_plan_without_funding(self):
        pair = funding_pair()
        pair[1].raw["planParts"][0]["productBookings"] = [dict(MEAL)]
        famly, p = self.run_all(pair, extend.FUNDING, "2027-08-31")
        self.assertEqual(sent_products(famly), [MEAL] * len(famly.bodies))      # previews and the save
        self.assertFalse([w for w in p.warnings if "charged twice" in w])

    def test_a_plan_already_doubled_is_put_right_when_saved_and_the_approver_is_told(self):
        for invoices in ([], [fees("2027-01-01", "2027-01-31")]):
            pair = advanced_pair(funded=True)
            for item in pair[1:] if not invoices else pair[:1]:
                item.raw["planParts"][0]["productBookings"].append(dict(MEAL))
            self.invoices = invoices
            famly = FakeFamly(pair)
            p, out = self.apply(famly, request("2027-07-31" if invoices else "2027-06-30", kind=extend.ADVANCED))
            self.assertApplied(out)
            self.assertEqual(sent_products(famly), [])
            self.assertTrue([w for w in p.warnings if "charged twice" in w])

    def test_a_stored_body_with_products_is_refused(self):
        self.invoices = [fees("2027-01-01", "2027-01-31")]
        # creates: the funded copy, then the copy without funding (which may keep booked ones, never automatic ones)
        for number, automatic in ((0, False), (0, True), (1, True)):
            famly = FakeFamly(funding_pair())
            p = self.propose(famly)
            plan_update.approve(p.update_id, "U1")
            row = update_store.get(p.update_id)
            row.body["creates"][number]["plan"]["planParts"][0]["productBookings"] = [{**MEAL, "isVirtual": automatic}]
            with mock.patch.object(update_store, "get", side_effect=lambda _id: row):
                with self.assertRaises(plan_update.PlanUpdateRefused):
                    self.commit(famly, p.update_id)
            self.assertEqual(famly.writes(), [])

    def doubled_funding_pair(self, end=None):
        pair = funding_pair(end)
        pair[0].raw["planParts"][0]["productBookings"].append(dict(MEAL))
        return pair

    def test_a_doubled_funded_plan_is_never_stretched(self):
        self.assertHeld("funded_plan_has_products", self.doubled_funding_pair())
        self.assertHeld("funded_plan_has_products", self.doubled_funding_pair("2027-09-01"))
        self.invoices = [fees("2027-01-01", "2027-01-31")]         # a copy is sent without them: put right
        famly = FakeFamly(self.doubled_funding_pair())
        p, out = self.apply(famly)
        self.assertApplied(out)
        self.assertEqual(sent_products(famly), [])
        self.assertTrue([w for w in p.warnings if "charged twice" in w])

    def test_products_booked_in_before_the_commit_refuse(self):
        famly = FakeFamly(funding_pair())
        p = self.propose(famly)
        plan_update.approve(p.update_id, "U1")
        famly.nodes[0]["planParts"][0]["productBookings"].append(dict(MEAL))
        with self.assertRaises(plan_update.PlanUpdateRefused):
            self.commit(famly, p.update_id)
        self.assertEqual(famly.writes(), [])

    def test_an_edit_whose_preview_books_products_is_not_saved(self):
        pair = advanced_pair(funded=True)
        rest = mock.Mock()
        node = {**pair[1].raw, "from": "2027-07-01"}
        node["planParts"] = [{**node["planParts"][0], "productBookings": [dict(MEAL)]}]
        rest.request.return_value = {"plan": node}
        with self.assertRaisesRegex(ed.EditRefused, "books products"):
            ed.move_plan_start(ed.PlanEditRest(rest), pair[1], date(2027, 7, 1), today=TODAY, confirm=True, plans=pair)
        self.assertEqual(rest.request.call_count, 1)               # the preview only


class CommitGuardTests(Base):
    def approved(self, famly):
        p = self.propose(famly)
        plan_update.approve(p.update_id, "U1")
        return p.update_id

    def test_nothing_is_sent_unless_every_gate_is_open(self):
        famly = FakeFamly(funding_pair())
        update_id = self.propose(famly).update_id
        with self.assertRaises(plan_update.PlanUpdateRefused):   # not approved
            self.commit(famly, update_id)
        plan_update.approve(update_id, "U1")
        for kw in ({"settings": DRY}, {"settings": plan_update.Settings(mode="live")}, {"confirm": False},
                   {"today": date(2027, 9, 1)}):
            with self.subTest(kw), self.assertRaises(plan_update.PlanUpdateRefused):
                self.commit(famly, update_id, **kw)
        with self.assertRaises(plan_update.PlanUpdateRefused):   # the change of hours commit never takes this row
            plan_update.commit(update_id, confirm=True, settings=LIVE, reader=famly.reader, today=TODAY)
        self.assertEqual(famly.writes(), [])
        self.assertEqual(update_store.get(update_id).status, update_store.APPROVED)

    def test_a_month_invoiced_after_the_preview_refuses(self):
        famly = FakeFamly(funding_pair())
        update_id = self.approved(famly)
        self.invoices = [fees("2027-01-01", "2027-01-31")]
        with self.assertRaises(plan_update.PlanUpdateRefused):
            self.commit(famly, update_id)
        self.assertEqual(famly.writes(), [])

    def test_changed_plans_child_end_or_delete_right_refuse(self):
        def change_plan(f):
            f.nodes[1]["version"] = 99

        def change_end(f):
            f.child_end = "2027-06-30"

        for change in (change_plan, change_end):
            with self.subTest(change.__name__):
                famly = FakeFamly(funding_pair())
                update_id = self.approved(famly)
                change(famly)
                with self.assertRaises(plan_update.PlanUpdateRefused):
                    self.commit(famly, update_id)
                self.assertEqual(famly.writes(), [])
        famly = FakeFamly(funding_pair("2027-09-01"))
        update_id = self.approved(famly)
        famly.nodes[1]["behaviors"] = []
        with self.assertRaises(plan_update.PlanUpdateRefused):
            self.commit(famly, update_id)
        self.assertEqual(famly.writes(), [])

    def test_a_second_commit_writes_nothing(self):
        famly = FakeFamly(funding_pair())
        update_id = self.approved(famly)
        self.assertApplied(self.commit(famly, update_id))
        done = list(famly.writes())
        with self.assertRaises(plan_update.PlanUpdateRefused):
            self.commit(famly, update_id)
        self.assertEqual(famly.writes(), done)

    def test_each_failed_step_stops_the_rest_with_its_code(self):
        jan = [fees("2027-01-01", "2027-01-31")]
        cases = [("end_move_failed", funding_pair(), [], {"fail": ["PUT"]}, 1),
                 ("end_not_set", funding_pair(), [], {"join": False}, 1),
                 ("end_delete_failed", funding_pair("2027-09-01"), [], {"fail": ["DELETE"]}, 1),
                 ("end_set_failed", funding_pair("2027-09-01"), [], {"fail": ["PUT"]}, 2),
                 ("end_create_failed", funding_pair(), jan, {"fail": ["POST"]}, 1),
                 ("end_second_create_failed", funding_pair(), jan, {"fail": ["POST2"]}, 2)]
        for code, plans, self.invoices, how, writes in cases:
            with self.subTest(code):
                famly = FakeFamly(plans, **how)
                _, out = self.apply(famly)
                self.assertEqual((out.status, out.detail), (update_store.NEEDS_ATTENTION, code))
                self.assertEqual(len(famly.writes()), writes)
                self.assertIn(code, messages.COMMIT_TEXT)

    def test_a_create_that_reads_back_differently_stops(self):
        self.invoices = [fees("2027-01-01", "2027-01-31")]
        famly = FakeFamly(funding_pair())
        update_id = self.approved(famly)
        post = famly.post

        def unfunded(path, params=None, json_body=None):
            out = post(path, params, json_body)
            if params["preview"] == "false":
                famly.nodes[-1]["publicFundingSettings"] = None
            return out
        famly.post = unfunded
        out = self.commit(famly, update_id)
        self.assertEqual(out.detail, "end_create_not_set")
        self.assertEqual(len(famly.writes()), 1)

    def test_a_copy_saved_without_its_discount_is_not_applied(self):
        self.invoices = [fees("2027-01-01", "2027-01-31")]
        famly = FakeFamly(advanced_pair())
        p = self.propose(famly, request("2027-07-31", kind=extend.ADVANCED))
        plan_update.approve(p.update_id, "U1")
        post = famly.post

        def no_discount(path, params=None, json_body=None):
            out = post(path, params, json_body)
            if params["preview"] == "false":
                famly.nodes[-1]["planParts"][0]["discounts"] = []
            return out
        famly.post = no_discount
        self.assertEqual(self.commit(famly, p.update_id).detail, "end_create_not_set")

    def test_a_move_that_changes_a_plans_content_is_flagged(self):
        famly = FakeFamly(funding_pair())
        update_id = self.approved(famly)
        send = famly.request

        def drops_funding(method, path, params=None, json_body=None):
            out = send(method, path, params, json_body)
            if method == "PUT" and "preview" not in params:
                famly.nodes[0]["publicFundingSettings"] = None
            return out
        famly.request = drops_funding
        out = self.commit(famly, update_id)
        self.assertEqual((out.status, out.detail), (update_store.NEEDS_ATTENTION, "end_content_changed"))

    def test_every_stop_code_has_a_message(self):
        import re
        source = Path(extend.__file__).read_text()
        for code in set(re.findall(r'"(end_[a-z_]+)"', source)) - {"end_date_unchanged", "end_date_differs"}:
            self.assertIn(code, messages.COMMIT_TEXT)
        for code in set(re.findall(r'ExtendError\("([a-z_]+)"', source)):
            self.assertIn(code, messages.HOLD_TEXT)


class ProbeTests(Base):
    def probe(self, famly, step, **kw):
        from actions.plan_update import probe
        lines = []
        with mock.patch.object(probe, "load_test_children"), \
                mock.patch.object(probe, "verify_test_children", return_value={"HDCITY": CHILD}):
            result = probe.run("HDCITY", step, rest=famly, reader=famly.reader, today=date(2027, 1, 20), confirm=True,
                               out=lines.append, reports_dir=Path(self.tmp.name), **kw)
        return result, lines

    def test_a_started_plan_moves_only_with_started_and_content_is_compared(self):
        famly = FakeFamly(funding_pair())
        with self.assertRaises(ed.EditRefused):
            self.probe(famly, "move-start", plan_id="plan-base-01", new_from=date(2027, 9, 1))
        self.assertEqual(famly.writes(), [])
        result, _ = self.probe(famly, "move-start", plan_id="plan-base-01", new_from=date(2027, 9, 1), started=True)
        self.assertEqual(result["contentChanged"], {"moved plan": [], "previous plan": []})

    def test_copy_reads_back(self):
        famly = FakeFamly(funding_pair())
        result, _ = self.probe(famly, "copy", plan_id="plan-fund-01", new_from=date(2027, 3, 1))
        self.assertTrue(result["created"])
        self.assertEqual(result["contentChanged"], {"copy": []})


class EditorFlagTests(unittest.TestCase):
    def test_a_started_plan_needs_the_flag(self):
        plans, later = funding_pair(), date(2027, 1, 20)
        with self.assertRaises(ed.EditRefused):
            ed.check_move(plans[1], date(2027, 9, 1), later, plans)
        ed.check_move(plans[1], date(2027, 9, 1), later, plans, started_ok=True)
        with self.assertRaises(ed.EditRefused):
            ed.check_delete(plans, date(2026, 12, 31), later)
        self.assertEqual(len(ed.check_delete(plans, date(2026, 12, 31), later, started_ok=True)), 1)
        with self.assertRaises(ed.EditRefused):
            ed.check_end(plans[0], date(2027, 9, 1), later, plans[:1])
        ed.check_end(plans[0], date(2027, 9, 1), later, plans[:1], ended_ok=True)


class WorkerTests(Base):
    def deal(self, **over):
        return deal(**{"change_of_hours": "No", "famly_childid": CHILD, "funding_reconfirmation_received": "Yes",
                       "grace_period_end_date": "2026-12-31", "funding_reconfirmation_new_grace_period_end": "2027-08-31",
                       "funding_reconfirmation_new_end_date": "2027-07-31",
                       "funding_reconfirmation_approval": "Approved", **over})

    ADVANCED_DEAL = {"funding_reconfirmation_received": "No", "advanced_fee_extension_requested": "Yes",
                     "advanced_fee_extension_approval": "Approved", "advanced_fee_discount_end_date": "2026-12-31",
                     "advanced_fee_extension_new_end_date": "2027-06-30"}

    def run_pass(self, famly, hub, settings=DRY):
        self.notifier = FakeNotifier()
        extra = {k: v for k, v in self.kw(famly).items() if k in ("rest", "invoices")}
        Worker(hub, self.notifier, settings=settings, plans_reader=famly.reader, catalogue=lambda: CATALOGUE,
               today=TODAY, extend_propose=lambda r, **kw: extend.propose(r, settings=DRY, **extra, **kw),
               extend_commit=lambda u, **kw: extend.commit(u, backup_dir=self.backups, **extra, **kw)).run_once()

    def test_approved_deal_to_slack_to_famly_and_hubspot(self):
        self.invoices = [fees("2027-01-01", "2027-01-31")]
        famly, hub = FakeFamly(funding_pair()), FakeHub(self.deal())
        _, job = store.enqueue(DEAL, extend.FUNDING)
        self.run_pass(famly, hub)
        text, job_id, nonce = self.notifier.gates[0]
        for part in ("Funding reconfirmation", "31/12/2026 now, 31/08/2027", "From 01/02/2027 to 31/08/2027: Funded",
                     "From 01/01/2027 to 31/01/2027 is already invoiced"):
            self.assertIn(part, text)
        self.run_pass(famly, hub, LIVE)                          # no click yet: nothing written
        self.assertEqual(famly.writes(), [])
        approval.handle_click(approval.slack.ACTION_PLAN_CHANGE_APPROVE, f"{job_id}:{nonce}", "U1")
        self.run_pass(famly, hub, LIVE)
        self.assertEqual(store.get(job.id).status, store.DONE)
        self.assertEqual(hub.statuses, [(DEAL, "pending", "")])   # applied goes with the dates, in one PATCH
        self.assertEqual(hub.applied, [(DEAL, extend.FUNDING, "2027-08-31", "2027-07-31")])
        self.assertIn("- Funding Reconfirmation Due Date: 31/07/2027", text)
        self.assertNotIn("invoice by hand", text)
        self.assertEqual(set(hub.kinds), {extend.FUNDING})
        self.assertEqual(len(famly.writes()), 2)

    def test_approval_values_and_missing_dates_hold(self):
        cases = [("not_approved", {"funding_reconfirmation_approval": "Pending"}),
                 ("not_approved", {"funding_reconfirmation_approval": "Yes"}),
                 ("end_date_unchanged", {"funding_reconfirmation_new_grace_period_end": "2026-12-31"}),
                 ("current_end_date_missing", {"grace_period_end_date": ""}),
                 ("new_funding_end_missing", {"funding_reconfirmation_new_end_date": ""}),
                 ("funding_end_after_grace", {"funding_reconfirmation_new_end_date": "2027-09-30"}),
                 ("no_famly_childid", {"famly_childid": ""})]
        for number, (code, over) in enumerate(cases, 1):
            with self.subTest(code=code, over=over):
                _, job = store.enqueue(str(number), extend.FUNDING)
                hub = FakeHub(self.deal(**over))
                self.run_pass(FakeFamly(funding_pair()), hub)
                self.assertEqual(store.get(job.id).hold_code, code)
                self.assertEqual((hub.statuses, self.notifier.gates), ([], []))

    def approve_and_commit(self, famly, hub, kind=extend.FUNDING, between=None):
        store.enqueue(DEAL, kind)
        self.run_pass(famly, hub)
        text, job_id, nonce = self.notifier.gates[0]
        approval.handle_click(approval.slack.ACTION_PLAN_CHANGE_APPROVE, f"{job_id}:{nonce}", "U1")
        if between:
            between()
        self.run_pass(famly, hub, LIVE)
        return text, store.get(job_id)

    def advanced_run(self, between=None, tag="U0TEST1", prices=()):
        famly = FakeFamly(advanced_pair())
        famly.price_changes = list(prices)
        hub = FakeHub(self.deal(**self.ADVANCED_DEAL, child_first_name="Ann", child_last_name="Test"))
        with mock.patch.dict(os.environ, {"ADVANCED_FEE_INVOICE_SLACK": tag}):
            text, job = self.approve_and_commit(famly, hub, extend.ADVANCED, between and (lambda: between(famly)))
        return text, job, hub

    def test_advanced_fee_approval_and_the_invoice_request(self):
        text, job, hub = self.advanced_run()
        self.assertEqual((job.status, hub.applied), (store.DONE, [(DEAL, extend.ADVANCED, "2027-06-30", "None")]))
        for part in ("- Advanced Fee Discount End Date: 30/06/2027", "discount 10% now, 5% for these months",
                     "With the Advanced Fee Discount (10%)", "With the Advanced Fee Discount (5%)", "*Total: £3,840.60*"):
            self.assertIn(part, text)
        self.assertNotIn("<@", text)
        self.assertEqual(len(self.notifier.notices), 2)
        asked = self.notifier.notices[-1]
        self.assertTrue(asked.startswith("<@U0TEST1> "))
        for part in ("Ann Test", f"HubSpot deal ID: {DEAL}", "Covers: January 2027 to June 2027 (6 months)",
                     "Advanced Fee Discount: 5%", "- January 2027: £640.10", "- June 2027: £640.10",
                     "*Total: £3,840.60*", "do not take it off again"):
            self.assertIn(part, asked)
        self.assertNotIn("⚠️", asked)

    def test_no_or_bad_tag_still_posts(self):
        for tag in ("", "!channel", "not-an-id"):
            self.advanced_run(tag=tag)
            self.assertTrue(self.notifier.notices[-1].startswith("🧾"))

    def test_the_request_uses_the_saved_figures_and_says_when_they_differ(self):
        self.advanced_run(between=lambda famly: famly.price_changes.append(("2027-02-01", 600.0)))
        asked = self.notifier.notices[-1]
        self.assertIn("*Total: £3,640.10*", asked)
        self.assertIn("The approval showed a total of £3,840.60", asked)

    def test_unreadable_figures_never_block_the_famly_side(self):
        with mock.patch.object(extend, "saved_advance", side_effect=RuntimeError("x")):
            _, job, hub = self.advanced_run()
        self.assertEqual((job.status, len(hub.applied)), (store.DONE, 1))
        self.assertIn("could not be read", self.notifier.notices[-1])
        with mock.patch.object(extend, "month_estimates", side_effect=[[["2027-01", 1.0]], RuntimeError("x")]):
            self.advanced_run()
        self.assertIn("These are the approved figures", self.notifier.notices[-1])

    def test_no_invoice_request_for_funding_or_a_failed_write(self):
        self.approve_and_commit(FakeFamly(funding_pair()), FakeHub(self.deal()))
        self.assertFalse([n for n in self.notifier.notices if "invoice to create" in n])
        self.approve_and_commit(FakeFamly(advanced_pair(), fail=["POST"]), FakeHub(self.deal(**self.ADVANCED_DEAL)),
                                extend.ADVANCED)
        self.assertEqual(len(self.notifier.notices), 1)
        self.assertIn("OLD discount", self.notifier.notices[0])

    def test_a_request_changed_after_the_preview_is_never_copied_or_cleared(self):
        for change in ({"funding_reconfirmation_new_end_date": "2027-06-30"}, {"grace_period_end_date": "2027-01-31"},
                       {"funding_reconfirmation_new_grace_period_end": "2027-12-31"},
                       {"funding_reconfirmation_received": ""}):
            with self.subTest(change):
                famly, hub = FakeFamly(funding_pair()), FakeHub(self.deal())
                _, job = self.approve_and_commit(famly, hub, between=lambda: hub.deal.update(change))
                self.assertEqual((job.status, hub.applied), (store.DONE, []))
                self.assertEqual(hub.statuses[-1], (DEAL, "applied", ""))
                self.assertIn("Funding End Date: 31/07/2027", self.notifier.notices[-1])

    def test_deal_unreadable_or_patch_failing_after_the_famly_write(self):
        for attribute, text in (("error", "did not copy"), ("write_error", "could not be updated")):
            with self.subTest(attribute):
                famly, hub = FakeFamly(funding_pair()), FakeHub(self.deal())
                _, job = self.approve_and_commit(famly, hub,
                                                 between=lambda: setattr(hub, attribute, RuntimeError("down")))
                self.assertEqual((job.status, hub.applied), (store.DONE, []))
                self.assertIn(text, self.notifier.notices[-1])
                self.assertIn("Grace Period End date: 31/08/2027", self.notifier.notices[-1])
                self.assertEqual(len(famly.writes()), 1)

    def test_a_store_error_after_the_famly_write_still_sets_the_status_and_asks(self):
        famly, hub = FakeFamly(funding_pair()), FakeHub(self.deal())
        real, reads = extend.stored_request, []

        def second_read_fails(update_id):          # the commit reads the row first; the copy step reads it again
            reads.append(update_id)
            if len(reads) > 1:
                raise RuntimeError("locked")
            return real(update_id)
        with mock.patch.object(extend, "stored_request", side_effect=second_read_fails):
            _, job = self.approve_and_commit(famly, hub)
        self.assertEqual((job.status, hub.applied, hub.statuses[-1]), (store.DONE, [], (DEAL, "applied", "")))
        self.assertIn("did not copy", self.notifier.notices[-1])

    def test_a_funding_end_not_later_than_the_current_one_is_warned_about(self):
        for current, warned in (("2027-07-31", True), ("2026-11-30", False), ("", False)):
            with self.subTest(current):
                _, job = store.enqueue("9" + str(len(current)) + current[:4], extend.FUNDING)
                self.run_pass(FakeFamly(funding_pair()), FakeHub(self.deal(funding_end_date=current)))
                self.assertEqual("not later than" in self.notifier.gates[0][0], warned)

    def test_a_failed_famly_write_copies_nothing(self):
        famly, hub = FakeFamly(funding_pair(), fail=["PUT"]), FakeHub(self.deal())
        _, job = self.approve_and_commit(famly, hub)
        self.assertEqual((job.hold_code, hub.applied), ("end_move_failed", []))
        self.assertEqual(hub.statuses[-1], (DEAL, "needs_attention", "end_move_failed"))

    def test_the_exact_hubspot_patch(self):
        writer = HubSpotDealWriter.__new__(HubSpotDealWriter)
        end, funding_end = date(2027, 8, 31), date(2027, 7, 31)
        with mock.patch.object(writer, "_call") as call:
            writer.write_plan_change_applied("1", extend.FUNDING, end, funding_end)
            writer.write_plan_change_applied("1", extend.ADVANCED, end, None)
            for bad in ((extend.FUNDING, end, None), (extend.FUNDING, "2027-08-31", funding_end),
                        ("change_of_hours", end, None)):
                with self.assertRaises(ValueError):
                    writer.write_plan_change_applied("1", *bad)
        sent = [(c.args[:2], c.kwargs["json_body"]["properties"], c.kwargs["attempts"]) for c in call.call_args_list]
        self.assertEqual(sent, [
            (("PATCH", "/crm/v3/objects/deals/1"), {
                "famly_funding_reconfirmation_status": "applied", "famly_plan_change_note": "",
                "grace_period_end_date": "2027-08-31", "funding_end_date": "2027-07-31",
                "funding_reconfirmation_due_date": "2027-07-31", "funding_reconfirmation_received": "",
                "funding_reconfirmation_new_end_date": "", "funding_reconfirmation_new_grace_period_end": "",
                "funding_reconfirmation_approval": ""}, 1),
            (("PATCH", "/crm/v3/objects/deals/1"), {
                "famly_advanced_fee_extension_status": "applied", "famly_plan_change_note": "",
                "advanced_fee_discount_end_date": "2027-08-31", "advanced_fee_extension_requested": "",
                "advanced_fee_extension_new_end_date": "", "advanced_fee_extension_approval": ""}, 1)])

    def test_reject_sets_the_kinds_own_status(self):
        famly, hub, click = FakeFamly(funding_pair()), FakeHub(self.deal()), FakeHub()
        store.enqueue(DEAL, extend.FUNDING)
        self.run_pass(famly, hub)
        _, job_id, nonce = self.notifier.gates[0]
        with mock.patch.object(approval, "_writer", return_value=click):
            approval.handle_click(approval.slack.ACTION_PLAN_CHANGE_REJECT, f"{job_id}:{nonce}", "U1")
        self.assertEqual((click.statuses, click.kinds), ([(DEAL, "needs_attention", "rejected")], [extend.FUNDING]))

    def test_reader_builds_the_advanced_fee_request(self):
        d = deal(change_of_hours="No", advanced_fee_extension_requested="Yes", advanced_fee_extension_approval="Approved",
                 advanced_fee_extension_new_end_date="2027-08-31", advanced_fee_discount_end_date="2026-12-31")
        _, changes = reader.check(d, STAGES, today=TODAY)
        change = next(c for c in changes if c.kind == extend.ADVANCED)
        self.assertTrue(reader.is_approved(change))
        self.assertEqual(change.request.new_end, date(2027, 8, 31))

    def test_hubspot_status_property_per_kind(self):
        writer = HubSpotDealWriter.__new__(HubSpotDealWriter)
        with mock.patch.object(writer, "_call") as call:
            writer.write_plan_change_status("1", extend.ADVANCED, "applied", "")
            self.assertEqual(call.call_args.kwargs["json_body"], {"properties": {
                "famly_advanced_fee_extension_status": "applied", "famly_plan_change_note": ""}})
            with self.assertRaises(ValueError):
                writer.write_plan_change_status("1", "leave_date", "applied")
            self.assertEqual(call.call_count, 1)


if __name__ == "__main__":
    unittest.main()
