"""plan-update-probe: try the plan EDIT on the three TEST children only (var/test_children.json, verified
isTestChild true), to confirm live that moving a future plan's start also moves the previous plan's end.

    list        the child's plans (ids and dates only). Read-only.
    move-start  move one FUTURE plan's start (--plan-id, --new-from). Without --confirm only Famly's preview is
                sent; with --confirm the plan is saved once, read back, and the join checked: the plan before it
                must now end on the new start (`to` exclusive).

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


def run(site: str, step: str, *, rest, plan_id: str | None = None, new_from: date | None = None,
        new_to: date | None = None, after: date | None = None, confirm: bool = False, today: date | None = None, out: Callable[[str], None] = print,
        reader=None, store_path=None, reports_dir: Path | None = None) -> dict:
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
        moved = edit.move_plan_start(editor, target, new_from, today=today, confirm=confirm, plans=before)
        out(f"preview: {plan_id} {moved['previewFrom']} .. {moved['previewTo'] or 'open'}")
        result.update(moved)
        if moved["saved"]:
            after = _plans(reader, child_id)
            rows += [("after", p.id, *_span(p)) for p in after]
            out("after:")
            for p in after:
                out(f"  {p.id}  {_span(p)[0]} .. {_span(p)[1]}")
            earlier = [p for p in after if p.id != plan_id and _span(p)[0] < new_from.isoformat()]
            prev = earlier[-1] if earlier else None
            joined = prev is not None and _span(prev)[1] == new_from.isoformat()
            moved_ok = any(p.id == plan_id and _span(p)[0] == new_from.isoformat() for p in after)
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
                                  plans=before)
        out(f"preview: {plan_id} {ended['previewFrom']} .. {ended['previewTo'] or 'open'}")
        result.update(ended)
        if ended["saved"]:
            after_plans = _plans(reader, child_id)
            rows += [("after", p.id, *_span(p)) for p in after_plans]
            ok = any(p.id == plan_id and _span(p)[1] == new_to.isoformat() for p in after_plans)
            result["planEndsOnNewTo"] = ok
            out(f"check: plan ends on {new_to} = {ok}")
        else:
            out("preview only (no --confirm): nothing was saved")
    elif step == "delete-after":
        if after is None:
            raise ProbeRefused("delete-after needs --after")
        doomed = edit.check_delete(before, after, today)
        out("to delete: " + (", ".join(str(p.id) for p in doomed) or "none"))
        sent = edit.delete_plans_after(edit.PlanDeleteRest(rest), before, after, today=today, confirm=confirm,
                                       backup_dir=Path(__file__).resolve().parents[2] / "var" / "plan-backups")
        result["deleted"] = sent
        if sent:
            left = {p.id for p in _plans(reader, child_id)}
            rows += [("after", pid, "", "deleted" if pid not in left else "STILL PRESENT") for pid in sent]
            result["allGone"] = not (left & set(sent))
            out(f"check: all gone = {result['allGone']}")
        elif not confirm:
            out("list only (no --confirm): nothing was deleted")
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
