"""deposit-invoice-probe: read-only; how Famly shows a deposit job's sent invoices as paid. See probe.invoice_probe."""

import argparse
import sys

from core.rest_client import RestClient

from . import probe

NAME = "deposit-invoice-probe"
HELP = "Read-only: for one deposit job, read its sent invoices in Famly and print their paid/status fields (ids only)"


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--job-id", required=True)


def handle(args: argparse.Namespace):
    try:
        return probe.invoice_probe(args.job_id, RestClient())
    except probe.ProbeRefused as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(3) from None
