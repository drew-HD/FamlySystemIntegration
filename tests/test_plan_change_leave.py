"""Leave date change (Drew 2026-12-07): editor end/delete guards, reasons, leave.propose / leave.commit, and the
worker's routing. Fakes and made-up ids only."""

import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from actions.plan_change import approval, leave, reader, store
from actions.plan_change.worker import Worker
from actions.plan_update import editor as ed
from actions.plan_update import runner as plan_update
from actions.plan_update import store as update_store
from actions.read_child_plans.runner import parse_plan
from tests.test_plan_change_approve import DEAL, STAGES, FakeHub, FakeNotifier, deal
from tests.test_plan_estimate import CHILD, list_call_plan

TODAY = date(2026, 12, 7)
LEAVE = date(2027, 3, 31)
DEL = [{"id": "CanSavePlan"}, {"id": "CanDeletePlan"}]
LIVE = plan_update.Settings(mode="live", commit_enabled=True)
DRY = plan_update.Settings(mode="dry")


def plan(pid, start, end, behaviors=DEL):
    return parse_plan(list_call_plan(id=pid, **{"from": start}, to=end, behaviors=behaviors))


def standard():
    """In force 2026-09-01..2027-09-01 (covers the leave date), then two later plans."""
    return [plan("plan-now-0001", "2026-09-01", "2027-09-01"), plan("plan-next-001", "2027-09-01", "2028-01-01"),
            plan("plan-last-001", "2028-01-01", None)]


class FakeRest:
    """Famly: the child summary, plan previews/saves and deletes. Keeps the plans in step with writes."""

    def __init__(self, plans, start="2026-09-01", end=None, preview_to=None, fail_delete=False, new_id=None,
                 ignore_save=False, fail_save=False, rename_on_delete=None):
        self.plans, self.start, self.end, self.new_id = list(plans), start, end, new_id
        self.ignore_save, self.fail_save, self.rename_on_delete = ignore_save, fail_save, rename_on_delete
        self.preview_to, self.fail_delete = preview_to, fail_delete
        self.calls = []

    def get(self, path, params=None):
        self.calls.append(("GET", path))
        return {"child": {"localStartDate": self.start, "localEndDate": self.end}}

    def request(self, method, path, params=None, json_body=None):
        self.calls.append((method, path, dict(params or {})))
        pid = path.rsplit("/", 1)[1]
        if method == "DELETE":
            if self.fail_delete:
                raise RuntimeError("boom")
            self.plans = [p for p in self.plans if p.id != pid]
            if self.rename_on_delete:
                old, new = self.rename_on_delete
                self.plans = [plan(new, p.from_, p.to) if p.id == old else p for p in self.plans]
            return []
        body = dict(json_body["plan"])
        # As live (2026-12-07): while another plan starts after this one, Famly keeps the end at that plan's start.
        nxt = sorted(str(p.from_) for p in self.plans if p.id != pid and str(p.from_) > str(body["from"]))
        if nxt:
            body["to"] = nxt[0]
        if params.get("preview") == "true":
            if self.preview_to:
                body["to"] = self.preview_to
            return {"plan": body}
        if self.fail_save:
            raise RuntimeError("boom")
        if not self.ignore_save:
            self.plans = [plan(self.new_id or p.id, p.from_, body["to"]) if p.id == pid else p for p in self.plans]
        return {"plan": body}

    def reader(self, _child_id):
        return SimpleNamespace(plans=list(self.plans))

    def writes(self):
        return [c for c in self.calls if c[0] == "DELETE" or (c[0] == "PUT" and "preview" not in c[2])]


class FakeGql:
    def __init__(self, rest, set_end=True):
        self.rest, self.set_end, self.calls = rest, set_end, []

    def execute(self, query_path, variables, operation_name):
        self.calls.append((operation_name, variables))
        if self.set_end:
            self.rest.end = variables["childActiveDates"]["endInfo"]["endDate"]
        return {}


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

    def request(self, when=LEAVE, reasons=("Relocation", "Price")):
        return leave.LeaveRequest(CHILD, when, leave.REASON_ID, list(reasons))

    def propose(self, rest, when=LEAVE, settings=DRY):
        return leave.propose(self.request(when), settings=settings, rest=rest, reader=rest.reader, today=TODAY)

    def commit(self, rest, update_id, gql=None, settings=LIVE, today=TODAY):
        return leave.commit(update_id, confirm=True, settings=settings, rest=rest, gql=gql or FakeGql(rest),
                            reader=rest.reader, today=today, backup_dir=self.backups)

    def approved(self, rest, when=LEAVE):
        proposal = self.propose(rest, when)
        self.assertTrue(plan_update.approve(proposal.update_id, "U1"))
        return proposal


class EditorTests(unittest.TestCase):
    def test_set_end_on_the_plan_in_force_previews_then_saves_only_to(self):
        rest = FakeRest(standard()[:1])                        # no later plan in Famly (else it keeps the end)
        target = standard()[0]
        out = ed.set_plan_end(ed.PlanEditRest(rest), target, date(2027, 4, 1), today=TODAY, confirm=True,
                              plans=[target])
        self.assertTrue(out["saved"])
        (_, _, q1), (_, _, q2) = [c for c in rest.calls]
        self.assertEqual((q1, q2), ({"preview": "true", "version": "3"}, {"version": "3"}))
        self.assertEqual(rest.plans[0].to, "2027-04-01")
        self.assertEqual(rest.plans[0].from_, "2026-09-01")

    def test_set_end_guards(self):
        now = standard()[0]
        cases = [
            ("ended plan", plan("plan-old-0001", "2026-01-01", "2026-12-07"), date(2027, 1, 1), None),
            ("new end today", now, TODAY, None),
            ("before start", plan("plan-fut-0001", "2027-02-01", None), date(2027, 2, 1), None),
            ("same end", now, date(2027, 9, 1), None),
            ("overlaps a later plan", now, date(2027, 10, 1), standard()[1]),
            ("preview moves dates", now, date(2027, 4, 1), "preview"),
        ]
        for name, target, new_to, extra in cases:
            with self.subTest(name):
                rest = FakeRest([target], preview_to="2027-05-01" if extra == "preview" else None)
                others = [target] + ([extra] if extra not in (None, "preview") else [])
                with self.assertRaises(ed.EditRefused):
                    ed.set_plan_end(ed.PlanEditRest(rest), target, new_to, today=TODAY, confirm=True, plans=others)
                self.assertEqual(rest.writes(), [])

    def test_delete_after_backs_up_then_deletes_latest_first(self):
        rest, plans = FakeRest(standard()), standard()
        with tempfile.TemporaryDirectory() as tmp:
            sent = ed.delete_plans_after(ed.PlanDeleteRest(rest), plans, LEAVE, today=TODAY, confirm=True,
                                         backup_dir=tmp)
            self.assertEqual(sent, ["plan-last-001", "plan-next-001"])
            self.assertTrue((Path(tmp) / CHILD / "plan-next-001.json").exists())
            self.assertTrue((Path(tmp) / CHILD / "plan-last-001.json").exists())
        self.assertEqual([p.id for p in rest.plans], ["plan-now-0001"])

    def test_delete_guards_and_no_confirm(self):
        no_perm = [standard()[0], plan("plan-next-001", "2027-09-01", None, behaviors=[{"id": "CanSavePlan"}])]
        with self.assertRaises(ed.EditRefused):
            ed.check_delete(no_perm, LEAVE, TODAY)
        rest = FakeRest(standard())
        self.assertEqual(ed.delete_plans_after(ed.PlanDeleteRest(rest), standard(), LEAVE, today=TODAY,
                                               confirm=False, backup_dir="/nonexistent"), [])
        self.assertEqual(rest.calls, [])
        with self.assertRaises(ed.EditRefused):                      # a plan already started is never deleted
            ed.check_delete(standard(), date(2026, 8, 1), TODAY)


class ReasonTests(unittest.TestCase):
    def test_reason_is_always_other_and_the_reasons_go_in_the_note(self):
        self.assertEqual(leave.REASON_ID, "01JNZQVJHK2F5X7S1174MZNQHT")
        self.assertEqual(leave.additional_info(["Price", "Relocation"]), "Leave reasons: Price, Relocation")
        self.assertEqual(leave.additional_info([]), "")

    def test_reader_builds_the_request_and_holds_bad_deals(self):
        def check(**over):
            d = deal(**{"change_of_hours": "No", "end_date": "2027-03-31", "leave_reasons": "Relocation;Price",
                        "leave_date_approved": "Yes", **over})
            return reader.leave_date(d, CHILD, TODAY)
        ok = check()
        self.assertEqual((ok.status, ok.approval, ok.request.reason_id), ("ok", "Yes", leave.REASON_ID))
        self.assertEqual((ok.request.leave_date, ok.request.reasons), (LEAVE, ["Relocation", "Price"]))
        self.assertEqual(check(end_date="").status, "none")
        self.assertEqual(check(end_date="2026-12-01").errors, ["leave_date_past"])
        self.assertEqual((check(leave_reasons="").status, check(leave_reasons="").request.reasons), ("ok", []))


class ProposeTests(Base):
    def test_shorten_lists_the_edit_and_deletes_and_writes_nothing(self):
        rest = FakeRest(standard())
        p = self.propose(rest)
        self.assertEqual((p.plan_id, p.old_to, p.new_to, p.edit_needed), ("plan-now-0001", "2027-09-01",
                                                                         "2027-04-01", True))
        self.assertEqual(p.delete_ids, ["plan-next-001", "plan-last-001"])
        self.assertEqual(rest.writes(), [])
        row = update_store.get(p.update_id)
        self.assertEqual((row.status, row.body["kind"], row.body["reasonId"]), ("previewed", "leave_date",
                                                                                 leave.REASON_ID))

    def test_the_approver_is_told_when_booked_products_come_off_a_funded_plan(self):
        from actions.plan_change import messages
        doubled = plan("plan-now-0001", "2026-09-01", "2027-09-01")
        doubled.raw["planParts"][0]["productBookings"] = [{"productId": "meals", "day": "MONDAY", "amount": 1}]
        p = self.propose(FakeRest([doubled]))
        self.assertIn("products_removed", p.notes)
        self.assertIn("charged twice", messages.leave_gate_text("Ann", "1", p))
        self.assertNotIn("products_removed", self.propose(FakeRest(standard())).notes)

    def test_extend_past_the_last_plan_extends_it(self):
        rest = FakeRest([plan("plan-now-0001", "2026-09-01", "2027-02-01")])
        p = self.propose(rest)
        self.assertEqual((p.plan_id, p.new_to, p.delete_ids, p.notes), ("plan-now-0001", "2027-04-01", [],
                                                                        ["extended"]))

    def test_leave_on_the_last_day_of_a_plan_boundary(self):
        rest = FakeRest(standard())
        p = self.propose(rest, when=date(2027, 8, 31))           # last covered day of plan-now (to exclusive)
        self.assertEqual((p.plan_id, p.edit_needed), ("plan-now-0001", False))
        self.assertEqual(p.delete_ids, ["plan-next-001", "plan-last-001"])

    def test_hard_errors(self):
        cases = [
            ("leave_date_past", FakeRest(standard()), date(2026, 12, 6)),
            ("leave_before_start", FakeRest(standard(), start="2027-05-01"), LEAVE),
            ("child_start_unknown", FakeRest(standard(), start=None), LEAVE),
            ("no_plan_before_leave_date", FakeRest([plan("plan-fut-0001", "2027-06-01", None)]), LEAVE),
            ("plan_edit_refused", FakeRest([plan("plan-now-0001", "2026-09-01", None)], preview_to="2027-05-01"),
             LEAVE),
            ("no_change", FakeRest([plan("plan-now-0001", "2026-09-01", "2027-04-01")], end="2027-03-31"), LEAVE),
        ]
        for code, rest, when in cases:
            with self.subTest(code), self.assertRaises(leave.LeaveError) as ctx:
                self.propose(rest, when)
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(rest.writes(), [])

    def test_mode_off_refuses(self):
        with self.assertRaises(plan_update.PlanUpdateRefused):
            self.propose(FakeRest(standard()), settings=plan_update.Settings(mode="off"))


class CommitTests(Base):
    def test_full_commit_in_order_reads_back(self):
        rest = FakeRest(standard())
        p = self.approved(rest)
        gql = FakeGql(rest)
        out = self.commit(rest, p.update_id, gql)
        self.assertEqual(out.status, update_store.COMMITTED)
        (op, variables), = gql.calls
        self.assertEqual(op, "EditChildActiveDates")
        self.assertEqual(variables["childActiveDates"], {"startDate": "2026-09-01", "endInfo": {
            "endDate": "2027-03-31", "reasonForLeavingId": leave.REASON_ID,
            "additionalInfo": "Leave reasons: Relocation, Price"}})
        self.assertEqual([(c[0], c[1].rsplit("/", 1)[1]) for c in rest.writes()],     # deletes BEFORE the end
                         [("DELETE", "plan-last-001"), ("DELETE", "plan-next-001"), ("PUT", "plan-now-0001")])
        puts = [c for c in rest.calls if c[0] == "PUT"]
        self.assertEqual([c[2].get("preview") for c in puts], ["true", None])     # previewed just before the save
        self.assertEqual([(x.id, x.to) for x in rest.plans], [("plan-now-0001", "2027-04-01")])
        with self.assertRaises(plan_update.PlanUpdateRefused):       # committed: never again
            self.commit(rest, p.update_id)

    def test_famly_giving_the_saved_plan_a_new_id_still_reads_back(self):
        rest = FakeRest(standard(), new_id="plan-now-0002")              # as Famly does live (2026-12-07)
        p = self.approved(rest)
        out = self.commit(rest, p.update_id, FakeGql(rest))
        self.assertEqual(out.status, update_store.COMMITTED, out.detail)
        self.assertEqual([(x.id, x.to) for x in rest.plans], [("plan-now-0002", "2027-04-01")])

    def test_plan_end_that_does_not_read_back_holds_after_the_deletes(self):
        rest = FakeRest(standard(), ignore_save=True)                   # the save "succeeds" but nothing changes
        p = self.approved(rest)
        out = self.commit(rest, p.update_id, FakeGql(rest))
        self.assertEqual((out.status, out.detail), (update_store.NEEDS_ATTENTION, "plan_end_not_set"))
        self.assertEqual(len([c for c in rest.writes() if c[0] == "DELETE"]), 2)

    def test_end_save_failing_after_the_deletes_holds_and_is_never_retried(self):
        rest = FakeRest(standard(), fail_save=True)
        p = self.approved(rest)
        out = self.commit(rest, p.update_id, FakeGql(rest))
        self.assertEqual((out.status, out.detail), (update_store.NEEDS_ATTENTION, "plan_end_failed"))
        self.assertEqual([c[0] for c in rest.writes()], ["DELETE", "DELETE", "PUT"])
        self.assertTrue((self.backups / CHILD / "plan-next-001.json").exists())
        with self.assertRaises(plan_update.PlanUpdateRefused):
            self.commit(rest, p.update_id)

    def test_with_later_plans_the_end_is_not_previewed_at_propose(self):
        rest = FakeRest(standard())
        p = self.propose(rest)
        self.assertEqual(rest.calls and [c for c in rest.calls if c[0] == "PUT"], [])
        self.assertFalse(update_store.get(p.update_id).body["endPreviewed"])
        alone = FakeRest([plan("plan-now-0001", "2026-09-01", None)])
        p = self.propose(alone)
        self.assertEqual([c[2] for c in alone.calls if c[0] == "PUT"], [{"preview": "true", "version": "3"}])
        self.assertTrue(update_store.get(p.update_id).body["endPreviewed"])

    def test_local_end_guards_still_refuse_at_propose(self):
        # The leave date falls in a gap: the plan before it has ended (never edited), a later plan would be deleted.
        rest = FakeRest([plan("plan-old-0001", "2026-01-01", "2026-06-01"), plan("plan-fut-0001", "2027-06-01", None)],
                        start="2026-01-01")
        with self.assertRaises(leave.LeaveError) as ctx:
            self.propose(rest)
        self.assertEqual(ctx.exception.code, "plan_edit_refused")
        self.assertEqual([c for c in rest.calls if c[0] != "GET"], [])

    def test_end_already_right_is_still_checked_after_the_deletes(self):
        # Leave the day before the next plan: the end already equals leave + 1 at the preview (no edit needed).
        nxt = [plan("plan-now-0001", "2026-09-01", "2027-04-01"), plan("plan-next-001", "2027-04-01", None)]
        rest = FakeRest(nxt)
        p = self.approved(rest)
        rest.rename_on_delete = None
        orig = rest.request

        def reopen(method, path, params=None, json_body=None):           # Famly reopens the end after the delete
            out = orig(method, path, params, json_body)
            if method == "DELETE":
                rest.plans = [plan(x.id, x.from_, None) for x in rest.plans]
            return out
        rest.request = reopen
        out = self.commit(rest, p.update_id, FakeGql(rest))
        self.assertEqual(out.status, update_store.COMMITTED, out.detail)
        self.assertEqual([(x.id, x.to) for x in rest.plans], [("plan-now-0001", "2027-04-01")])   # end set again
        self.assertEqual([c[0] for c in rest.writes()], ["DELETE", "PUT"])

    def test_fallback_lookup_refuses_an_ambiguous_or_moved_plan(self):
        for renamed in ([plan("plan-a", "2026-09-01", "2027-09-01"), plan("plan-b", "2026-09-01", "2027-09-01")],
                        [plan("plan-a", "2026-09-01", "2027-06-01")]):
            with self.subTest(renamed=[x.id for x in renamed]):
                rest = FakeRest(standard())
                p = self.approved(rest)
                orig = rest.request

                def swap(method, path, params=None, json_body=None, _orig=orig, _rest=rest, _new=renamed):
                    out = _orig(method, path, params, json_body)
                    if method == "DELETE":
                        _rest.plans = [x for x in _rest.plans if x.id != "plan-now-0001"] + list(_new)
                    return out
                rest.request = swap
                out = self.commit(rest, p.update_id, FakeGql(rest))
                self.assertEqual((out.status, out.detail), (update_store.NEEDS_ATTENTION, "plan_end_target_gone"))
                self.assertFalse([c for c in rest.writes() if c[0] == "PUT"])

    def test_plan_to_end_found_by_its_start_when_its_id_changed(self):
        rest = FakeRest(standard(), rename_on_delete=("plan-now-0001", "plan-now-0009"))
        p = self.approved(rest)
        out = self.commit(rest, p.update_id, FakeGql(rest))
        self.assertEqual(out.status, update_store.COMMITTED, out.detail)
        self.assertEqual([(x.id, x.to) for x in rest.plans], [("plan-now-0009", "2027-04-01")])

    def test_write_guards_send_nothing(self):
        rest = FakeRest(standard())
        p = self.propose(rest)                                       # previewed, not approved
        with self.assertRaises(plan_update.PlanUpdateRefused):
            self.commit(rest, p.update_id)
        plan_update.approve(p.update_id, "U1")
        for settings in (DRY, plan_update.Settings(mode="live", commit_enabled=False)):
            with self.subTest(settings), self.assertRaises(plan_update.PlanUpdateRefused):
                self.commit(rest, p.update_id, settings=settings)
        with self.assertRaises(plan_update.PlanUpdateRefused):       # leave date passed
            self.commit(rest, p.update_id, today=date(2027, 4, 1))
        rest.plans.append(plan("plan-new-0001", "2028-06-01", None))  # plans changed since the preview
        with self.assertRaises(plan_update.PlanUpdateRefused):
            self.commit(rest, p.update_id)
        rest.plans.pop()
        rest.start = "2026-08-01"                                    # start changed since the preview
        with self.assertRaises(plan_update.PlanUpdateRefused):
            self.commit(rest, p.update_id)
        self.assertEqual(rest.writes(), [])
        self.assertEqual(update_store.get(p.update_id).status, update_store.APPROVED)

    def test_plan_guards_rerun_before_the_claim_and_any_write(self):
        # (a) extend case: the plan has ended by the commit day
        rest = FakeRest([plan("plan-now-0001", "2026-09-01", "2027-02-01")])
        p = self.approved(rest, when=date(2027, 3, 31))
        with self.assertRaises(plan_update.PlanUpdateRefused):
            self.commit(rest, p.update_id, today=date(2027, 2, 1))
        # (b) a later plan lost CanDeletePlan (the fingerprint does not see behaviors)
        rest2 = FakeRest(standard())
        p2 = self.approved(rest2)
        rest2.plans[1] = plan("plan-next-001", "2027-09-01", "2028-01-01", behaviors=[{"id": "CanSavePlan"}])
        gql = FakeGql(rest2)
        with self.assertRaises(plan_update.PlanUpdateRefused):
            self.commit(rest2, p2.update_id, gql)
        for r, pid in ((rest, p.update_id), (rest2, p2.update_id)):
            self.assertEqual(r.writes(), [])
            self.assertEqual(update_store.get(pid).status, update_store.APPROVED)
        self.assertEqual(gql.calls, [])

    def test_extend_is_said_in_slack(self):
        from actions.plan_change import messages
        p = self.propose(FakeRest([plan("plan-now-0001", "2026-09-01", "2027-02-01")]))
        self.assertIn("EXTENDED", messages.leave_gate_text("Alice", DEAL, p))

    def test_plan_update_commit_refuses_a_leave_row(self):
        rest = FakeRest(standard())
        p = self.approved(rest)
        with self.assertRaises(plan_update.PlanUpdateRefused):
            plan_update.commit(p.update_id, confirm=True, settings=LIVE, reader=rest.reader, today=TODAY)

    def test_dates_not_read_back_stops_before_the_plans(self):
        rest = FakeRest(standard())
        p = self.approved(rest)
        out = self.commit(rest, p.update_id, FakeGql(rest, set_end=False))
        self.assertEqual((out.status, out.detail), (update_store.NEEDS_ATTENTION, "active_dates_not_set"))
        self.assertEqual(rest.writes(), [])

    def test_delete_failure_holds_before_the_end_is_sent(self):
        rest = FakeRest(standard(), fail_delete=True)
        p = self.approved(rest)
        out = self.commit(rest, p.update_id)
        self.assertEqual((out.status, out.detail), (update_store.NEEDS_ATTENTION, "plan_delete_failed"))
        self.assertEqual([c[0] for c in rest.writes()], ["DELETE"])   # one delete tried, never retried; end not sent


class WorkerTests(Base):
    def run_pass(self, rest, hub, commit=None, settings=DRY):
        self.notifier = FakeNotifier()
        Worker(hub, self.notifier, settings=settings, plans_reader=rest.reader, today=TODAY,
               leave_propose=lambda req, **kw: leave.propose(req, settings=DRY, rest=rest, **kw),
               leave_commit=commit).run_once()

    def leave_deal(self, **over):
        return deal(**{"change_of_hours": "No", "end_date": "2027-03-31", "leave_reasons": "Relocation;Price",
                       "leave_date_approved": "Yes", **over})

    def test_preview_gate_then_commit_without_hubspot_status(self):
        rest, hub = FakeRest(standard()), FakeHub(self.leave_deal())
        _, job = store.enqueue(DEAL, "leave_date")
        self.run_pass(rest, hub)
        text, job_id, nonce = self.notifier.gates[0]
        self.assertIn("Leave date", text)
        self.assertIn("plan-next-001, plan-last-001", text)
        self.assertEqual(store.get(job.id).status, store.AWAITING_APPROVAL)
        with mock.patch.object(approval, "_writer") as writer:
            approval.handle_click(approval.slack.ACTION_PLAN_CHANGE_APPROVE, f"{job_id}:{nonce}", "U1")
            writer.assert_not_called()
        calls = []

        def commit(update_id, **kw):
            calls.append(update_id)
            return self.commit(rest, update_id)
        self.run_pass(rest, hub, commit=commit, settings=LIVE)
        self.assertEqual(len(calls), 1)
        self.assertEqual(store.get(job.id).status, store.DONE)
        self.assertEqual(hub.statuses, [])
        self.assertIn("Leave date", self.notifier.notices[0])

    def test_not_approved_or_past_date_holds(self):
        for over, code in (({"leave_date_approved": "No"}, "not_approved"),
                           ({"end_date": "2026-12-01"}, "leave_date_past")):
            with self.subTest(code):
                deal_id = str(len(code))
                _, job = store.enqueue(deal_id, "leave_date")
                self.run_pass(FakeRest(standard()), FakeHub(self.leave_deal(**over)))
                self.assertEqual((store.get(job.id).status, store.get(job.id).hold_code), (store.HELD, code))

    def test_needs_attention_code_reaches_the_hold(self):
        rest, hub = FakeRest(standard()), FakeHub(self.leave_deal())
        _, job = store.enqueue(DEAL, "leave_date")
        p = self.approved(rest)
        store.transition(job.id, store.WAITING, store.AWAITING_APPROVAL, update_id=p.update_id, approval_nonce="n")
        store.transition(job.id, store.AWAITING_APPROVAL, store.APPROVED, approval_nonce=None)
        commit = lambda update_id, **kw: self.commit(rest, update_id, FakeGql(rest, set_end=False))  # noqa: E731
        self.run_pass(rest, hub, commit=commit, settings=LIVE)
        self.assertEqual(store.get(job.id).hold_code, "active_dates_not_set")
        self.assertEqual(hub.statuses, [])


if __name__ == "__main__":
    unittest.main()
