"""Change of hours commands: change-of-hours-enqueue, change-of-hours-worker, change-of-hours-status."""

import argparse

from . import runner, store


class SlackNotifier:
    def gate(self, text: str, value: str):
        from integrations import slack
        return slack.post_change_of_hours_gate(text, value)

    def notice(self, text: str):
        from integrations import slack
        return slack.post_notice(text)


class Enqueue:
    NAME = "change-of-hours-enqueue"
    HELP = "Queue a deal for the change of hours pipeline (same as the webhook)"

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--deal-id", required=True)

    @staticmethod
    def handle(args: argparse.Namespace):
        if not str(args.deal_id).isdigit():
            print("--deal-id must be digits only")
            return 2
        result, job = store.enqueue(str(args.deal_id), source="cli")
        print(f"{result}: job {job.id} ({job.status})")
        return 0


class Worker:
    NAME = "change-of-hours-worker"
    HELP = "One pass of the change of hours pipeline. Needs CHANGE_OF_HOURS_MODE dry or live"

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        pass

    @staticmethod
    def handle(args: argparse.Namespace):
        from core.hubspot import HubSpotClient
        if runner.mode() == runner.MODE_OFF:
            print("CHANGE_OF_HOURS_MODE is off; nothing done")
            return 0
        counts = runner.Worker(HubSpotClient(), SlackNotifier()).run_once()
        print(f"change-of-hours-worker: {counts}; {store.status_counts()}")
        return 0


class Status:
    NAME = "change-of-hours-status"
    HELP = "List change of hours jobs (ids, status and hold codes only)"

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        pass

    @staticmethod
    def handle(args: argparse.Namespace):
        everything = store.ACTIVE + (store.DONE, store.DRY_DONE, store.NEEDS_ATTENTION, store.HELD, store.REJECTED)
        for job in store.jobs(everything):
            print(f"{job.id} deal={job.deal_id} child={job.child_id or '-'} from={job.effective_date or '-'} "
                  f"{job.status}{' ' + job.hold_code if job.hold_code else ''}")
        return 0
