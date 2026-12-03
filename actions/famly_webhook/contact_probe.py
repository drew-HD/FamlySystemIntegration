"""famly-sync-contact-probe: try the contact sync's two HubSpot writes on a TEST deal only (ONBOARD_TEST_DEAL_IDS),
before branch 4 is merged (Drew 2026-12-03). Nothing is sent to Famly.

    list           the deal's contacts: ids, whether each carries the Bill Payer label and has a work_number.
    contact-patch  PATCH `work_number` on one contact on the deal (`write_contact_details`), read it back.
    label-move     put the Bill Payer label on one contact on the deal and take it off the others
                   (`remove_bill_payer_label` then `add_bill_payer_label`: HubSpot allows one Bill Payer per deal),
                   read the links back: the label must be on
                   that contact only and every other label must still be there.
Without --confirm a write step only says what it would send. Each call is sent once, never retried. Prints ids and
yes/no only (never numbers) and writes reports/famly_sync_contact_probe_<stamp>.csv. Each live run is approved by
Drew.
"""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path
from typing import Callable

from actions.adhoc_probe.runner import ProbeRefused

from . import contact_sync

REPORTS_DIR = Path("reports")
TEST_WORK_NUMBER = "+442079460000"


def _labelled(links: dict, type_id: int) -> list:
    return sorted(cid for cid, types in links.items() if any(t.get("typeId") == type_id for t in types))


def _links(hubspot, deal_id: str) -> dict:
    return {str(i["id"]): i.get("types") or [] for i in hubspot.associations("deal", deal_id, "contact")}


def run(deal_id: str, step: str, *, hubspot, test_deals, contact_id: str | None = None,
        value: str = TEST_WORK_NUMBER, confirm: bool = False, out: Callable[[str], None] = print,
        reports_dir: Path | None = None) -> dict:
    if str(deal_id) not in test_deals:
        raise ProbeRefused("that deal is not on ONBOARD_TEST_DEAL_IDS")
    label = contact_sync._label_type(hubspot)
    before = _links(hubspot, deal_id)
    rows = []
    out(f"TEST DEAL {deal_id}: {len(before)} contact(s)")
    for cid, types in sorted(before.items()):
        has_work = bool(str(hubspot.get_contact(cid).get(contact_sync.WORK_NUMBER) or "").strip())
        bp = any(t.get("typeId") == label["typeId"] for t in types)
        out(f"  {cid}  bill_payer={'yes' if bp else 'no'}  work_number={'yes' if has_work else 'no'}")
        rows.append(("before", cid, bp, has_work))
    result = {"dealId": str(deal_id), "step": step, "confirm": confirm}
    if step in ("contact-patch", "label-move"):
        if not contact_id or contact_id not in before:
            raise ProbeRefused("--contact-id must be a contact on the test deal")
    if step == "contact-patch":
        if not confirm:
            out(f"would PATCH work_number on {contact_id} (no --confirm: nothing sent)")
        else:
            hubspot.write_contact_details(contact_id, {contact_sync.WORK_NUMBER: value})   # once, never retried
            back = str(hubspot.get_contact(contact_id).get(contact_sync.WORK_NUMBER) or "")
            ok = contact_sync._phone(back) == contact_sync._phone(value)
            result["readBackMatches"] = ok
            out(f"check: work_number read back matches = {ok}")
    elif step == "label-move":
        others = [c for c in _labelled(before, label["typeId"]) if c != contact_id]
        if not confirm:
            out(f"would remove Bill Payer from {others or 'none'} and add it to {contact_id} (no --confirm)")
        else:   # one Bill Payer per deal in HubSpot: the old one comes off first, as in the sync
            for other in others:
                hubspot.remove_bill_payer_label(deal_id, other, label)
            if contact_id not in _labelled(before, label["typeId"]):
                hubspot.add_bill_payer_label(deal_id, contact_id, label, keep_types=before[contact_id])
            after = _links(hubspot, deal_id)
            only = _labelled(after, label["typeId"]) == [contact_id]
            kept = all({t.get("typeId") for t in before[c]} - {label["typeId"]}
                       <= {t.get("typeId") for t in after.get(c, [])} for c in before)
            result.update({"labelOnlyOnTarget": only, "otherLabelsKept": kept})
            out(f"check: label only on {contact_id} = {only}; other labels kept = {kept}")
            rows += [("after", cid, cid in _labelled(after, label["typeId"]), "") for cid in sorted(after)]
    elif step != "list":
        raise ProbeRefused(f"unknown step {step}")
    target = Path(reports_dir or REPORTS_DIR)
    target.mkdir(parents=True, exist_ok=True)
    report = target / f"famly_sync_contact_probe_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    with report.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["when", "contact_id", "bill_payer", "has_work_number"])
        writer.writerows(rows)
    result["report"] = str(report)
    return result
