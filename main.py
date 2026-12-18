"""CLI dispatcher.

Thin by design and stays that way: it collects the action CLI modules listed in
ACTIONS, wires up their subcommands, and calls the matching handler. All action
logic lives in `actions/<name>/runner.py` (server-importable) and all action CLI
wiring lives in `actions/<name>/cli.py`.

Register a new action by adding one import and one entry to ACTIONS below. Each
listed module must expose: NAME, HELP, add_args(parser), handle(args).
"""

import argparse
import json
import sys
from dataclasses import asdict, is_dataclass

from actions.contact_lookup import cli as contact_lookup
from actions.create_timeline import chain_cancel, chain_resume, chain_status, chain_sweep
from actions.delete_plans import delete_digest, delete_resume
from actions.hubspot_check import cli as hubspot_nightly_check
from actions.hubspot_check import cli_revert as hubspot_funding_start_revert
from actions.hubspot_plan_status import cli as hubspot_set_plan_status
from actions.hubspot_plan_uploaded import cli as hubspot_set_plan_uploaded
from actions.onboard import cli_enqueue as onboard_enqueue
from actions.child_creation import cli as child_creation_enqueue
from actions.onboard import cli_phone_audit as onboard_phone_audit
from actions.onboard import cli_status as onboard_status
from actions.onboard import cli_worker as onboard_worker
from actions.adhoc_audit import cli as adhoc_audit
from actions.adhoc import cli_enqueue as adhoc_enqueue
from actions.adhoc import cli_status as adhoc_status
from actions.adhoc import cli_invoice as adhoc_invoice_send
from actions.adhoc import cli_worker as adhoc_worker
from actions.adhoc_requests import cli as adhoc_requests
from actions.adhoc_dates import cli as adhoc_leave_dates
from actions.adhoc_fte_check import cli as adhoc_fte_check
from actions.adhoc_probe import cli as adhoc_probe
from actions.adhoc_plan import cli as adhoc_dry_run
from actions.adhoc_probe import cli_write as adhoc_probe_write
from actions.billing_setup import cli as billing_setup_backfill
from actions.plan_update import cli as plan_update
from actions.plan_update import probe_cli as plan_update_probe
from actions.famly_webhook import cli as famly_webhook_summary
from actions.famly_webhook import cli_status as famly_sync_status
from actions.famly_webhook import cli_sync as famly_sync_run
from actions.famly_webhook import cli_contact_probe as famly_sync_contact_probe
from actions.famly_webhook import cli_backfill as famly_sync_backfill
from actions.plan_change import cli as plan_change_dry_run
from actions.plan_change.cli_worker import Enqueue as plan_change_enqueue
from actions.plan_change.cli_worker import Status as plan_change_status
from actions.plan_change.cli_worker import Worker as plan_change_worker
from actions.hubspot_work_number import cli as hubspot_work_number_migrate
from actions.hubspot_email_restore import cli as hubspot_email_restore
from actions.hubspot_bp_code import cli as hubspot_bp_code_sync
from actions.hubspot_invoice_link import cli as hubspot_invoice_link
from actions.deposit import cli_probe as deposit_probe
from actions.xero_probe.cli import BillPayerRefProbe as famly_bill_payer_ref_probe
from actions.xero_probe.cli import InvoiceProbe as famly_invoice_probe
from actions.xero_probe.cli import Probe as xero_probe
from actions.xero_sync.cli import ContactsSync as xero_contacts_sync
from actions.xero_sync.cli import InvoicesSync as xero_invoices_sync
from actions.xero_sync.cli import AutoSync as xero_sync_run
from actions.xero_sync.cli import ContactsArchive as xero_contacts_archive
from actions.deposit import cli_invoice_probe as deposit_invoice_probe
from actions.deposit.cli import Backfill as deposit_backfill
from actions.deposit.cli import Enqueue as deposit_enqueue
from actions.deposit.cli import Status as deposit_status
from actions.deposit.cli import Worker as deposit_worker
from actions.onboard_audit import cli as onboard_audit
from actions.testchild_seed import cli as testchild_seed
from actions.plan_check import cli as plan_check
from actions.onboard_quality import cli as onboard_quality_check
from actions.onboard_dry_run import cli as onboard_dry_run
from actions.plan_write import cli as plan_write
from actions.probe_bill_payers import cli as probe_bill_payers
from actions.probe_child_create import cli as probe_child_create
from actions.probe_child_create import cli_delete as probe_child_delete
from actions.probe_contact_create import cli as probe_contact_create
from actions.queue_timeline import (
    queue_cancel,
    queue_held,
    queue_list,
    queue_pause,
    queue_resume,
    queue_status,
    queue_worker,
)
from actions.pull_groups import cli as pull_groups
from actions.pull_institution_defaults import cli as pull_institution_defaults
from actions.pull_products import cli as pull_products
from actions.pull_references import cli as pull_references
from actions.pull_roster import cli as pull_roster
from actions.pull_sessions import cli as pull_sessions
from actions.reference_refresh import cli as reference_refresh
from actions.registry import cli_backfill as registry_backfill
from actions.registry import cli_lookup as registry_lookup
from actions.registry import cli_refresh as registry_refresh
from actions.registry import cli_remove as registry_remove
from actions.registry import cli_send as registry_send
from actions.registry import cli_stats as registry_stats
from actions.read_child_plans import cli as read_child_plans
from actions.staff_credentials import cli as staff_credentials
from actions.plan_write.runner import PlanCommitRefused
from core.client import GraphQLError, GraphQLHTTPError
from core.config import ConfigError
from core.hubspot import HubSpotError
from core.rest_client import RestHTTPError
from integrations.catalogue import UnknownInstitutionError

# One line per action. main.py does not grow beyond this list.
ACTIONS = [
    staff_credentials,
    read_child_plans,
    plan_write,
    plan_update,
    plan_update_probe,
    pull_sessions,
    pull_groups,
    pull_products,
    pull_institution_defaults,
    pull_references,
    reference_refresh,
    pull_roster,
    billing_setup_backfill,
    famly_webhook_summary,
    famly_sync_status,
    famly_sync_run,
    famly_sync_contact_probe,
    famly_sync_backfill,
    plan_change_dry_run,
    plan_change_enqueue,
    plan_change_worker,
    plan_change_status,
    contact_lookup,
    onboard_dry_run,
    onboard_enqueue,
    child_creation_enqueue,
    onboard_worker,
    onboard_status,
    onboard_phone_audit,
    hubspot_set_plan_uploaded,
    hubspot_set_plan_status,
    onboard_audit,
    adhoc_audit,
    adhoc_probe,
    adhoc_enqueue,
    adhoc_invoice_send,
    adhoc_worker,
    adhoc_requests,
    adhoc_leave_dates,
    adhoc_status,
    adhoc_dry_run,
    adhoc_probe_write,
    deposit_probe,
    deposit_invoice_probe,
    xero_probe,
    famly_bill_payer_ref_probe,
    xero_contacts_sync,
    xero_invoices_sync,
    xero_contacts_archive,
    xero_sync_run,
    famly_invoice_probe,
    deposit_enqueue,
    deposit_worker,
    deposit_status,
    deposit_backfill,
    registry_backfill,
    registry_lookup,
    registry_refresh,
    hubspot_nightly_check,
    adhoc_fte_check,
    hubspot_funding_start_revert,
    hubspot_work_number_migrate,
    hubspot_email_restore,
    hubspot_bp_code_sync,
    hubspot_invoice_link,
    registry_remove,
    registry_send,
    registry_stats,
    testchild_seed,
    plan_check,
    onboard_quality_check,
    probe_contact_create,
    probe_bill_payers,
    probe_child_create,
    probe_child_delete,
    chain_status,
    chain_cancel,
    chain_resume,
    chain_sweep,
    queue_worker,
    queue_status,
    queue_list,
    queue_held,
    queue_cancel,
    queue_pause,
    queue_resume,
    delete_resume,
    delete_digest,
]


def _print_result(result) -> None:
    def encode(obj):
        if is_dataclass(obj):
            return asdict(obj)
        return str(obj)

    print(json.dumps(result, default=encode, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="Query and write the Famly API (GraphQL and REST).",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)

    for module in ACTIONS:
        sub = subparsers.add_parser(module.NAME, help=module.HELP)
        module.add_args(sub)

    return parser


def _handler_for(name: str):
    for module in ACTIONS:
        if module.NAME == name:
            return module.handle
    raise KeyError(name)  # argparse's required subparser makes this unreachable


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handler = _handler_for(args.action)

    try:
        result = handler(args)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except GraphQLHTTPError as exc:
        print(f"HTTP error: {exc}", file=sys.stderr)
        return 1
    except GraphQLError as exc:
        print(f"GraphQL error: {exc}", file=sys.stderr)
        return 1
    except RestHTTPError as exc:
        print(f"HTTP error: {exc}", file=sys.stderr)
        return 1
    except HubSpotError as exc:
        print(f"HubSpot error: {exc}", file=sys.stderr)
        return 1
    except PlanCommitRefused as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 3
    except UnknownInstitutionError as exc:
        print(f"Invalid --institution: {exc}", file=sys.stderr)
        return 4

    _print_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
