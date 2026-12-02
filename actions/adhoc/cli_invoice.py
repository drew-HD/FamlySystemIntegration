"""adhoc-invoice-send: ONE-OFF manual send of the ad hoc invoice for a deal whose job finished (`done`) without one
(e.g. booked before ADHOC_INVOICE was on; Drew 2026-12-02). The same rules as the worker (actions/adhoc/invoice.py):
the child's one bill payer, period the Sunday after the last booked session, preview must equal the approved total,
"sending" saved before the request, never resent; then the deal moves to Invoice Sent (one PATCH).
Dry run (default) previews only (Famly saves nothing). Ids, codes and money only."""

import argparse
import logging
from datetime import date, timedelta

from . import config, deal_writeback, invoice, store

logger = logging.getLogger(__name__)

NAME = "adhoc-invoice-send"
HELP = "Send the ad hoc invoice for a finished (done) ad hoc job that has none; dry run previews only (--confirm sends)"


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--deal-id", required=True, metavar="ID", help="The ad hoc deal")
    parser.add_argument("--confirm", action="store_true", help="Send the invoice (otherwise preview only)")


def _clients():
    from actions.pull_roster.runner import _public_client
    from core.client import GraphQLClient
    from core.hubspot import HubSpotDealWriter

    gql = GraphQLClient()
    return gql, _public_client(), invoice.InvoiceWriter(gql), deal_writeback.DealWriter(HubSpotDealWriter())


def run(deal_id: str, confirm: bool, *, gql, public, writer, deal_writer, today: date) -> dict:
    job = store.latest_for_deal(deal_id)
    if job is None:
        return {"dealId": deal_id, "result": "no_job"}
    out = {"dealId": deal_id, "jobId": job.id}
    if job.status != store.DONE or not job.child_id or not job.plan:
        return {**out, "result": "refused_job_not_done", "status": job.status}
    if job.invoice_state is not None:
        return {**out, "result": "refused_invoice_already", "invoiceState": job.invoice_state,
                "invoiceId": job.invoice_id}
    if confirm and config.mode() != "live":
        return {**out, "result": "refused_mode_not_live"}       # the invoice is a live-mode write, like the worker
    if not confirm:
        from actions.deposit import config as deposit_config
        from actions.deposit import famly as deposit_famly
        from actions.deposit import reads as deposit_reads
        sunday = invoice.invoice_day(job.plan)
        if sunday is None:
            return {**out, "result": invoice.PERIOD_INVALID}
        payer_id, code = deposit_reads.the_bill_payer(public, job.plan["siteId"], job.child_id)
        if code:
            return {**out, "result": f"invoice_{code}"}
        due = (today + timedelta(days=deposit_config.invoice_due_days())).isoformat()
        rows = deposit_famly.preview_invoice(gql, payer_id, today.isoformat(), due, sunday.isoformat(),
                                             sunday.isoformat())
        return {**out, "result": "dry_run", "billPayerId": payer_id, "period": sunday.isoformat(),
                "approvedTotal": job.plan.get("totalAfterDiscount"),
                "preview": [{"ok": r["ok"], "total": r["total"], "errors": r["errors"]} for r in rows]}
    res = invoice.send(job, gql=gql, public=public, writer=writer, plan=job.plan, child_id=job.child_id,
                       today=today)
    outcomes = list(job.outcomes or []) + [f"invoice:{res.code}"]
    out.update(result=res.code, invoiceId=res.invoice_id, total=res.total)
    if res.code == invoice.SENT:
        out["stage"] = deal_writer.set_invoice_sent(deal_id)
        outcomes.append(f"hubspot:{out['stage']}")
    store.update(job.id, outcomes=outcomes)
    problem = (res.code if res.code in invoice.PROBLEMS
               else out.get("stage") if out.get("stage") == deal_writeback.STAGE_WRITE_FAILED else None)
    if problem:                                                 # status tooling flags it; never resent
        store.set_status(job.id, store.NEEDS_REVIEW, last_error_code=problem)
    logger.info("adhoc-invoice-send: deal=%s job=%s result=%s", deal_id, job.id, res.code)
    return out


def handle(args: argparse.Namespace):
    gql, public, writer, deal_writer = _clients()
    return run(args.deal_id, args.confirm, gql=gql, public=public, writer=writer, deal_writer=deal_writer,
               today=date.today())
