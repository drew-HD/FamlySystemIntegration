"""plan-update: change an existing child's plan from a date. Fakes-only prototype.

    plan-update preview CHILD_ID --from YYYY-MM-DD [--sessions SID:DAY,...] [--funding-hours N]
                        [--funding-minutes N] [--funding-type-ids A,B] [--funding-method M]
    plan-update approve UPDATE_ID [--user NAME]
    plan-update reject UPDATE_ID [--user NAME]
    plan-update commit UPDATE_ID --confirm
    plan-update show UPDATE_ID

PLAN_UPDATE_MODE gates it (off by default; dry = preview only; live = commit allowed).
"""

import argparse
from datetime import date

from . import runner, store

NAME = "plan-update"
HELP = "Update an existing plan from a date (new days and/or funding): preview, approve, commit"


def add_args(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="step", required=True)
    p = sub.add_parser("preview", help="Build and preview the new plan (no write)")
    p.add_argument("child_id")
    p.add_argument("--from", dest="effective", required=True, help="First day of the change (YYYY-MM-DD)")
    p.add_argument("--sessions", help="New weekly sessions: SESSION_ID:DAY,SESSION_ID:DAY")
    p.add_argument("--funding-hours", type=float)
    p.add_argument("--funding-minutes", type=float)
    p.add_argument("--funding-type-ids", help="Comma-separated funding type ids")
    p.add_argument("--funding-method")
    for step in ("approve", "reject"):
        s = sub.add_parser(step, help=f"{step.title()} a previewed update")
        s.add_argument("update_id")
        s.add_argument("--user")
    c = sub.add_parser("commit", help="Write an approved update (PLAN_UPDATE_MODE=live)")
    c.add_argument("update_id")
    c.add_argument("--confirm", action="store_true")
    s = sub.add_parser("show", help="Show a stored update")
    s.add_argument("update_id")


def parse_sessions(text: str | None) -> list[runner.SessionChoice] | None:
    if text is None:
        return None
    choices = []
    for item in (i.strip() for i in text.split(",") if i.strip()):
        session_id, sep, day = item.partition(":")
        if not sep:
            raise runner.PlanUpdateError("bad_sessions", f"{item!r} is not SESSION_ID:DAY")
        choices.append(runner.SessionChoice(session_id.strip(), day.strip().upper()))
    return choices


def request_from_args(args) -> runner.UpdateRequest:
    funding = None
    if any(v is not None for v in (args.funding_hours, args.funding_minutes, args.funding_type_ids,
                                   args.funding_method)):
        funding = runner.FundingChange(
            hours=args.funding_hours, minutes=args.funding_minutes, method=args.funding_method,
            funding_type_ids=None if args.funding_type_ids is None
            else [i.strip() for i in args.funding_type_ids.split(",") if i.strip()])
    return runner.UpdateRequest(args.child_id, date.fromisoformat(args.effective),
                                sessions=parse_sessions(args.sessions), funding=funding)


def handle(args: argparse.Namespace):
    if args.step == "preview":
        try:
            return runner.propose(request_from_args(args))
        except runner.PlanUpdateError as exc:
            return {"error": exc.code, "detail": str(exc)}
    if args.step == "approve":
        return {"approved": runner.approve(args.update_id, args.user)}
    if args.step == "reject":
        return {"rejected": runner.reject(args.update_id, args.user)}
    if args.step == "commit":
        return runner.commit(args.update_id, confirm=args.confirm)
    row = store.get(args.update_id)
    return row if row is not None else {"error": "not_found"}
