"""plan-update-probe: try the plan EDIT on the three TEST children only (var/test_children.json, verified
isTestChild true), to confirm live that moving a future plan's start also moves the previous plan's end.

    list        the child's plans (ids and dates only). Read-only.
    set-days    give one FUTURE plan new weekly days (--plan-id, --days MONDAY,WEDNESDAY: the plan's first booked
                session on each day). Without --confirm only Famly's preview is sent; with --confirm it is saved
                once and read back (the plan books exactly those days, dates unchanged).
    move-start  move one FUTURE plan's start (--plan-id, --new-from). Without --confirm only Famly's preview is
                sent; with --confirm the plan is saved once, read back, and the join checked: the plan before it
                must now end on the new start (`to` exclusive).

    copy        create a NEW plan copied from --plan-id, from --new-from to --new-to (exclusive; none = open), as a
                funding extension does. With --confirm it is created once and every plan is listed again.
    --started   with move-start, set-end or delete-after: allow a plan that has started (or ended, for set-end), as
                only a funding / advanced fee end date change does. Nothing on it may be invoiced.

Prints ids and dates only and writes reports/plan_update_probe_<stamp>.csv. Each live run is approved by Drew.
"""

from __future__ import annotations

import csv
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from actions.adhoc_probe.runner import ProbeRefused, load_test_children, verify_test_children
from actions.read_child_plans import runner as read_child_plans

from . import editor as edit

REPORTS_DIR = Path("reports")


def _span(plan) -> tuple[str, str]:
    return str(plan.from_ or "")[:10], (str(plan.to or "")[:10] or "open")


def _plans(reader, child_id: str) -> list:
    return sorted(reader(child_id).plans, key=lambda p: str(p.from_ or ""))


def content_changes(before_node: dict, after_node: dict) -> list[str]:
    """What a save changed besides dates and ids: field names only (plan_change.extend.content, plus `fundable`,
    charge rule exemptions and rounding adjustments, which the pipeline does not compare yet)."""
    from actions.plan_change.extend import content

    def extra(node: dict) -> dict:
        parts = node.get("planParts") or []
        return {"fundable": sorted(repr((b.get("sessionId"), b.get("day"), b.get("fundable")))
                                   for p in parts for b in p.get("sessionBookings") or []),
                "exemptions": [p.get("chargeRuleExemptions") or [] for p in parts],
                "adjustments": [p.get("totalAdjustments") or [] for p in parts]}

    a, b = {**content(before_node), **extra(before_node)}, {**content(after_node), **extra(after_node)}
    return [key for key in a if a[key] != b[key]]


def _report_content(result: dict, out, label: str, before_node: dict, plan) -> None:
    changed = ["plan not found"] if plan is None else content_changes(before_node, plan.raw)
    result.setdefault("contentChanged", {})[label] = changed
    out(f"check: {label} changed by the save (dates apart) = {', '.join(changed) or 'nothing'}")


def run(site: str, step: str, *, rest, plan_id: str | None = None, new_from: date | None = None,
        new_to: date | None = None, after: date | None = None, confirm: bool = False, days: list | None = None, today: date | None = None, out: Callable[[str], None] = print,
        reader=None, store_path=None, reports_dir: Path | None = None, started: bool = False) -> dict:
    today = today or date.today()
    children = verify_test_children(rest, load_test_children(store_path))
    child_id = children.get(site)
    if child_id is None:
        raise ProbeRefused(f"{site} is not a verified test child")
    reader = reader or (lambda cid: read_child_plans.run(cid, client=rest))
    before = _plans(reader, child_id)
    rows = [("before", p.id, *_span(p)) for p in before]
    out(f"TEST CHILD {site} {child_id}: {len(before)} plan(s)")
    for p in before:
        out(f"  {p.id}  {_span(p)[0]} .. {_span(p)[1]}")
    result = {"site": site, "childId": child_id, "step": step}
    if step == "move-start":
        if not plan_id or new_from is None:
            raise ProbeRefused("move-start needs --plan-id and --new-from")
        target = next((p for p in before if p.id == plan_id), None)
        if target is None:
            raise ProbeRefused("that plan is not one of this test child's plans")
        editor = edit.PlanEditRest(rest)
        moved = edit.move_plan_start(editor, target, new_from, today=today, confirm=confirm, plans=before,
                                     started_ok=started)
        out(f"preview: {plan_id} {moved['previewFrom']} .. {moved['previewTo'] or 'open'}")
        result.update(moved)
        if moved["saved"]:
            after = _plans(reader, child_id)
            rows += [("after", p.id, *_span(p)) for p in after]
            out("after:")
            for p in after:
                out(f"  {p.id}  {_span(p)[0]} .. {_span(p)[1]}")
            earlier = [p for p in after if _span(p)[0] < new_from.isoformat()]
            prev = earlier[-1] if earlier else None
            joined = prev is not None and _span(prev)[1] == new_from.isoformat()
            moved_ok = edit.plan_on_span(after, new_from, target.to) is not None    # Famly reissues the id
            _report_content(result, out, "moved plan", target.raw, edit.plan_on_span(after, new_from, target.to))
            old_prev = next((p for p in before if prev is not None and _span(p)[0] == _span(prev)[0]), None)
            if old_prev is not None:
                _report_content(result, out, "previous plan", old_prev.raw, prev)
            result.update({"previousPlanEndsOnNewStart": joined, "planStartsOnNewStart": moved_ok})
            out(f"check: plan starts on {new_from} = {moved_ok}; previous plan ends on it = {joined}")
        else:
            out("preview only (no --confirm): nothing was saved")
    elif step == "set-end":
        if not plan_id or new_to is None:
            raise ProbeRefused("set-end needs --plan-id and --new-to")
        target = next((p for p in before if p.id == plan_id), None)
        if target is None:
            raise ProbeRefused("that plan is not one of this test child's plans")
        ended = edit.set_plan_end(edit.PlanEditRest(rest), target, new_to, today=today, confirm=confirm,
                                  plans=before, ended_ok=started)
        out(f"preview: {plan_id} {ended['previewFrom']} .. {ended['previewTo'] or 'open'}")
        result.update(ended)
        if ended["saved"]:
            after_plans = _plans(reader, child_id)
            rows += [("after", p.id, *_span(p)) for p in after_plans]
            ok = edit.plan_on_span(after_plans, target.from_, new_to) is not None   # Famly reissues the id
            result["planEndsOnNewTo"] = ok
            _report_content(result, out, "plan", target.raw, edit.plan_on_span(after_plans, target.from_, new_to))
            out(f"check: plan ends on {new_to} = {ok}")
        else:
            out("preview only (no --confirm): nothing was saved")
    elif step == "set-days":
        if not plan_id or not days:
            raise ProbeRefused("set-days needs --plan-id and --days")
        target = next((p for p in before if p.id == plan_id), None)
        if target is None:
            raise ProbeRefused("that plan is not one of this test child's plans")
        booked = [b for part in (target.raw or {}).get("planParts") or [] for b in part.get("sessionBookings") or []]
        if not booked:
            raise ProbeRefused("the plan books no session")
        session_id = booked[0].get("sessionId")
        edit.check_days(target, today, before)
        body = edit.build_edit_body(target, sessions=[(session_id, day) for day in days])
        edit.set_plan_days(edit.PlanEditRest(rest), body, confirm=confirm)
        out(f"preview: {plan_id} books {', '.join(days)} (dates unchanged)")
        result["saved"] = bool(confirm)
        if confirm:
            after_plans = _plans(reader, child_id)
            rows += [("after", p.id, *_span(p)) for p in after_plans]
            now = edit.plan_on_span(after_plans, target.from_, target.to)          # Famly reissues the id
            ok = now is not None and edit.booked_days(now.raw) == edit.booked_days(body["plan"])
            result["planBooksNewDays"] = ok
            out(f"check: plan books exactly the new days, dates unchanged = {ok}")
        else:
            out("preview only (no --confirm): nothing was saved")
    elif step == "delete-after":
        if after is None:
            raise ProbeRefused("delete-after needs --after")
        doomed = edit.check_delete(before, after, today, started_ok=started)
        out("to delete: " + (", ".join(str(p.id) for p in doomed) or "none"))
        sent = edit.delete_plans_after(edit.PlanDeleteRest(rest), before, after, today=today, confirm=confirm,
                                       backup_dir=Path(__file__).resolve().parents[2] / "var" / "plan-backups",
                                       started_ok=started)
        result["deleted"] = sent
        if sent:
            left = {p.id for p in _plans(reader, child_id)}
            rows += [("after", pid, "", "deleted" if pid not in left else "STILL PRESENT") for pid in sent]
            result["allGone"] = not (left & set(sent))
            out(f"check: all gone = {result['allGone']}")
        elif not confirm:
            out("list only (no --confirm): nothing was deleted")
    elif step == "copy":
        from actions.plan_change.extend import copy_body, spans
        from actions.plan_write import runner as plan_runner
        if not plan_id or new_from is None:
            raise ProbeRefused("copy needs --plan-id and --new-from")
        target = next((p for p in before if p.id == plan_id), None)
        if target is None:
            raise ProbeRefused("that plan is not one of this test child's plans")
        body, _ = copy_body(target, new_from.isoformat(), new_to.isoformat() if new_to else None, "Probe copy")
        previewed = plan_runner.preview(body, 3, client=rest)
        out(f"preview: {_span(previewed.plan) if previewed.plan else 'no plan returned'}")
        result["saved"] = bool(confirm)
        if confirm:
            plan_runner.commit(body, 3, confirm=True, allowed_child_ids={child_id}, client=rest)
            after_plans = _plans(reader, child_id)
            rows += [("after", p.id, *_span(p)) for p in after_plans]
            for p in after_plans:
                out(f"  {p.id}  {_span(p)[0]} .. {_span(p)[1]}")
            result["created"] = [body["plan"]["from"], body["plan"]["to"]] in spans(after_plans)
            _report_content(result, out, "copy", body["plan"],
                            edit.plan_on_span(after_plans, body["plan"]["from"], body["plan"]["to"]))
            out(f"check: the copy reads back on its dates = {result['created']}")
        else:
            out("preview only (no --confirm): nothing was created")
    elif step != "list":
        raise ProbeRefused(f"unknown step {step}")
    target_dir = reports_dir or REPORTS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    report = target_dir / f"plan_update_probe_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    with report.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["when", "plan_id", "from", "to"])
        writer.writerows(rows)
    result["report"] = str(report)
    return result
