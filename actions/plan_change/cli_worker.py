"""Plan change commands: plan-change-worker, plan-change-enqueue, plan-change-status."""

import argparse

from . import reader, store


class Worker:
    NAME = "plan-change-worker"
    HELP = ("One pass of the plan change pipeline: preview approved changes of hours and post the Slack approval; "
            "write Slack-approved ones to Famly (only with PLAN_UPDATE_MODE=live and COMMIT_ENABLED=true) and set "
            "the deal's famly_change_of_hours_status. --loop runs it for ever (the famly-plan-change-worker "
            "service). Needs PLAN_UPDATE_MODE dry or live")

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--loop", action="store_true", help="Run for ever (the famly-plan-change-worker service)")
        parser.add_argument("--poll", type=float, default=20.0, help="Seconds between passes (default 20)")

    @staticmethod
    def handle(args: argparse.Namespace):
        from actions.plan_update import runner as plan_update
        from core.hubspot import HubSpotDealWriter
        from core.logging_setup import configure_logging

        from .notifier import SlackNotifier
        from .worker import Worker as W
        if plan_update.Settings.from_env().mode not in ("dry", "live"):
            print("PLAN_UPDATE_MODE is off; nothing done")
            return 0
        configure_logging()
        if args.loop:
            from core.worker_loop import run_loop

            # A FRESH Worker every pass: its stage names and today's date are never stale.
            run_loop(lambda: W(HubSpotDealWriter(), SlackNotifier()).run_once(), poll=args.poll,
                     name="plan-change-worker")
            return 0
        counts = W(HubSpotDealWriter(), SlackNotifier()).run_once()
        print(f"plan-change-worker: {counts['jobs']} job(s) looked at; {store.status_counts()}")
        return 0


class Enqueue:
    NAME = "plan-change-enqueue"
    HELP = "Queue a deal's plan change (same as the webhook)"

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--deal-id", required=True)
        parser.add_argument("--kind", default="change_of_hours", choices=reader.KINDS)

    @staticmethod
    def handle(args: argparse.Namespace):
        if not str(args.deal_id).isdigit():
            print("--deal-id must be digits only")
            return 2
        result, job = store.enqueue(str(args.deal_id), args.kind, source="cli")
        print(f"{result}: job {job.id} ({job.status})")
        return 0


class Status:
    NAME = "plan-change-status"
    HELP = "List plan change jobs (--all includes held and rejected)"

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--all", action="store_true")

    @staticmethod
    def handle(args: argparse.Namespace):
        statuses = store.ACTIVE + ((store.DONE, store.HELD, store.REJECTED) if args.all else ())
        for job in store.jobs(statuses):
            print(f"{job.id}  deal {job.deal_id}  {job.kind}  {job.status}"
                  f"{'  ' + job.hold_code if job.hold_code else ''}")
        print(store.status_counts())
        return 0
