"""hubspot-invoice-link (Drew 2026-12-11): HubSpot's Xero app syncs our pushed invoices into HubSpot but links them to
contacts by email, and our Xero contacts have none. This job adds the links by BP code instead.

    * HubSpot invoices created on/after 2026-12-01 -> our pushed invoice (var/xero_sync.sqlite3): by Xero invoice
      id when HubSpot has it, else by Xero invoice number only when the number is unique among our pushed invoices
      and among HubSpot's invoices, and the amount billed equals our total (the three Xero companies number
      separately, and HubSpot also holds invoices we never pushed). Otherwise listed, never linked;
    * -> its bill payer -> BP code (shared payers: the primary's) -> the ONE contact whose `famly_bill_payer_code`
      is that code -> link the invoice to that contact, and to the operations deals (registry) of the payer's
      children where that contact holds the Bill Payer label;
    * only missing links are added (`HubSpotDealWriter.link_invoice`, one request each, never retried); nothing is
      ever removed or edited. No payer, no code, no contact or several contacts = listed, not linked.
Dry run (default) writes nothing. CSV in reports/ with ids, numbers and codes only.
"""

import csv
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

REPORTS_DIR = Path("reports")
SINCE = datetime(2026, 12, 1, tzinfo=timezone.utc)
WRITE_PAUSE_SECONDS = 0.15

NOT_OURS, AMBIGUOUS_NUMBER, NO_PAYER, NO_CODE, NO_CONTACT, SEVERAL_CONTACTS, READ_FAILED = (
    "not_ours", "number_in_several_sites", "no_bill_payer", "no_bp_code", "no_contact_with_code",
    "several_contacts_with_code", "read_failed")
WOULD_LINK, LINKED, ALREADY, FAILED = "would_link", "linked", "already_linked", "failed"
AMOUNT_DIFFERS = "number_match_amount_differs"


def _cents(value) -> int | None:
    try:
        return round(float(value) * 100)
    except (TypeError, ValueError):
        return None


def match(invoice: dict, by_id: dict, by_number: dict, hubspot_numbers: dict) -> tuple[dict | None, str]:
    """(our pushed row, "") or (None, status). By Xero invoice id; else by Xero number ONLY when the number is
    unique among our pushed invoices AND among the HubSpot invoices read AND the amount billed equals our total
    (the three Xero companies number separately, and HubSpot also holds invoices we never pushed)."""
    xero_id = str(invoice.get("xero_invoice_id") or "").strip()
    if xero_id:
        return (by_id[xero_id], "") if xero_id in by_id else (None, NOT_OURS)
    number = str(invoice.get("hs_number") or "").strip()
    rows = by_number.get(number, []) if number else []
    if not rows:
        return None, NOT_OURS
    if len(rows) > 1 or hubspot_numbers.get(number, 0) > 1:
        return None, AMBIGUOUS_NUMBER
    total = rows[0].get("total_cents")
    if total is None or _cents(invoice.get("hs_amount_billed")) != total:
        return None, AMOUNT_DIFFERS
    return rows[0], ""


def run(hubspot, payer_children: dict, operations_deals, *, confirm: bool = False, writer=None,
        pushed: list | None = None, payer_codes: dict | None = None, reports_dir=None, sleep=time.sleep) -> dict:
    from actions.hubspot_bp_code import runner as bp
    from actions.xero_sync import store

    pushed = store.pushed_invoices() if pushed is None else pushed
    payer_codes = bp.codes() if payer_codes is None else payer_codes
    by_id = {r["xero_invoice_id"]: r for r in pushed if r.get("xero_invoice_id")}
    by_number: dict = {}
    for r in pushed:
        if r.get("xero_invoice_number"):
            by_number.setdefault(r["xero_invoice_number"], []).append(r)
    type_id = bp.label_type_id(hubspot)
    contact_cache: dict = {}
    deal_cache: dict = {}
    rows = []
    invoices = hubspot.search_invoices(str(int(SINCE.timestamp() * 1000)))
    hubspot_numbers: dict = {}
    for invoice in invoices:
        number = str(invoice.get("hs_number") or "").strip()
        if number:
            hubspot_numbers[number] = hubspot_numbers.get(number, 0) + 1
    for invoice in invoices:
        out = {"hubspot_invoice_id": invoice["id"], "xero_number": str(invoice.get("hs_number") or ""),
               "famly_invoice_id": "", "bill_payer_id": "", "code": "", "contact_id": "", "deal_ids": "",
               "status": ""}
        rows.append(out)
        ours, problem = match(invoice, by_id, by_number, hubspot_numbers)
        if not ours:
            out["status"] = problem
            continue
        payer = str(ours.get("bill_payer_id") or "")
        out["famly_invoice_id"], out["bill_payer_id"] = ours["famly_invoice_id"], payer
        if not payer:
            out["status"] = NO_PAYER
            continue
        code = (payer_codes.get(payer) or ("", ""))[1]
        out["code"] = code
        if not code:
            out["status"] = NO_CODE
            continue
        try:
            if code not in contact_cache:
                contact_cache[code] = hubspot.contacts_with_bill_payer_code(code)
            contacts = contact_cache[code]
            if len(contacts) != 1:
                out["status"] = SEVERAL_CONTACTS if contacts else NO_CONTACT
                continue
            contact = contacts[0]
            out["contact_id"] = contact
            if payer not in deal_cache:
                deals = sorted({d for child in payer_children.get(payer, []) for d in operations_deals(child)})
                deal_cache[payer] = [d for d in deals if bp.labelled_contact(hubspot, d, type_id)[0] == contact]
            deals = deal_cache[payer]
            out["deal_ids"] = " ".join(deals)
            have_contacts = {a["id"] for a in hubspot.associations("invoices", invoice["id"], "contacts")}
            have_deals = {a["id"] for a in hubspot.associations("invoices", invoice["id"], "deals")}
        except Exception as exc:  # noqa: BLE001 - one invoice must not stop the run
            logger.warning("invoice-link: invoice=%s read failed (%s)", invoice["id"], type(exc).__name__)
            out["status"] = READ_FAILED
            continue
        missing = ([("contacts", contact)] if contact not in have_contacts else []) + \
                  [("deals", d) for d in deals if d not in have_deals]
        if not missing:
            out["status"] = ALREADY
            continue
        if not confirm:
            out["status"] = WOULD_LINK
            continue
        out["status"] = LINKED
        for to_type, to_id in missing:
            try:
                (writer or hubspot).link_invoice(invoice["id"], to_type, to_id)    # one request, never retried
            except Exception as exc:  # noqa: BLE001 - one link must not stop the run
                out["status"] = FAILED
                logger.warning("invoice-link: invoice=%s -> %s %s not linked (%s, HTTP %s)", invoice["id"], to_type,
                               to_id, type(exc).__name__, getattr(exc, "status_code", None))
            sleep(WRITE_PAUSE_SECONDS)
    target_dir = Path(reports_dir or REPORTS_DIR)
    target_dir.mkdir(parents=True, exist_ok=True)
    tag = "" if confirm else "_dryrun"
    report = target_dir / f"invoice_link{tag}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    fields = ["hubspot_invoice_id", "xero_number", "famly_invoice_id", "bill_payer_id", "code", "contact_id",
              "deal_ids", "status"]
    with report.open("w", newline="", encoding="utf-8") as handle:
        out_csv = csv.DictWriter(handle, fieldnames=fields)
        out_csv.writeheader()
        out_csv.writerows(sorted(rows, key=lambda r: (r["status"], r["hubspot_invoice_id"])))
    counts: dict = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    mode = "live" if confirm else "dry_run"
    logger.info("invoice-link: mode=%s invoices=%d %s", mode, len(rows), dict(sorted(counts.items())))
    return {"mode": mode, "invoices": len(rows), "counts": dict(sorted(counts.items())), "report": str(report)}
