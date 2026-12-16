"""Slack text for plan changes. Child names are allowed in Slack (with the deal link); never phone numbers,
addresses or dates of birth. Nothing here is logged."""

from datetime import date, timedelta

from actions.adhoc.messages import deal_link
from actions.plan_estimate.runner import DOUBLED_NOTE
from integrations.slack import fmt_date

from . import extend

KIND_TITLE = {"change_of_hours": "Change of hours", "funding_reconfirmation": "Funding reconfirmation",
              "advanced_fee_extension": "Advanced fee extension", "leave_date": "Leave date"}
DAY_SHORT = {"MONDAY": "Mon", "TUESDAY": "Tue", "WEDNESDAY": "Wed", "THURSDAY": "Thu", "FRIDAY": "Fri"}
SLOT_TEXT = {"morning": "Morning", "afternoon": "Afternoon", "full_day": "Full day", "none": "none"}

HOLD_TEXT = {
    "not_supported_yet": "The server cannot write this kind of change to Famly yet. Change it in Famly by hand.",
    "not_requested": "The deal does not say a change was asked for (the Yes flag is not set).",
    "not_approved": "The change is not approved on the deal.",
    "adhoc_deal": "This is an ad hoc deal; plan changes are for operations deals only.",
    "deal_read_failed": "The deal could not be read from HubSpot.",
    "preview_failed": "Famly's preview of the new plan failed.",
    "plan_update_off": "PLAN_UPDATE_MODE is off, so the change could not be previewed.",
    "slack_post_failed": "The approval message could not be posted to Slack.",
    "start_date_missing": "The deal has no change of hours start date.",
    "start_date_past": "The change of hours start date has passed.",
    "saturday_not_supported": "Saturday sessions cannot be changed by the server yet.",
    "no_days_booked": "Every day is None: the new schedule has no sessions.",
    "no_famly_childid": "The deal has no Famly child id.",
    "no_plan_in_force": "The child has no Famly plan on the change date.",
    "several_plans_in_force": "More than one Famly plan covers the change date.",
    "sessions_not_in_catalogue": "The child's current sessions are not in the session catalogue.",
    "sessions_in_several_nodes": "The child's current sessions match more than one site or funding type.",
    "date_not_after_plan_start": "The change starts on or before the current plan's own start.",
    "later_plan_keeps_old_days": "A later Famly plan exists and would keep the old days. Change it by hand.",
    "later_plans_differ": "The child's later Famly plans changed while the change was being checked. Queue it again.",
    "later_plan_refused": "A later Famly plan cannot be given the new days (it has started, has several parts, or "
                          "lacks an id). Change it by hand.",
    "later_plan_preview": "Famly's preview of a later plan with the new days moved its dates or booked other days.",
    "plan_without_sessions": "One of the child's Famly plans books no session, so the new days cannot be mapped.",
    "slot_not_in_catalogue": "A Famly plan's session set has no session for one of the new slots.",
    "leave_date": "The Leave Date on the deal is not a date.",
    "leave_date_past": "The Leave Date has passed.",
    "child_summary_unreadable": "The child's dates could not be read from Famly.",
    "child_start_unknown": "Famly has no start date for the child.",
    "leave_before_start": "The Leave Date is before the child's start in Famly.",
    "no_plan_before_leave_date": "The child has no Famly plan starting on or before the Leave Date.",
    "plan_without_start": "One of the child's Famly plans has no start date.",
    "plan_edit_refused": "The plan end or the plans to delete failed a safety check (a plan has ended or started, "
                         "cannot be deleted, or Famly's preview moved other dates). Change it by hand.",
    "end_date_unchanged": "The new end date is the same as the current one.",
    "current_end_date_missing": "The deal has no current end date to change from.",
    "new_funding_end_missing": "The deal has no new funding end date. It is needed as the next reconfirmation due date.",
    "current_funding_end_unreadable": "The deal's current Funding End Date is not a date.",
    "funding_end_after_grace": "The new funding end date is after the new grace period end.",
    "new_end_past": "The new end date has passed.",
    "end_date_differs": "No Famly plan ends on the deal's current end date with the next one starting the day after. "
                        "Check the dates in HubSpot and Famly.",
    "no_next_plan": "No Famly plan follows the one that ends on the current end date, so there is nothing to move.",
    "plans_not_joined": "There is a gap or an overlap between the child's later Famly plans.",
    "plans_differ": "The plans before and after the current end date differ in more than this (days, discounts, "
                    "products or billing), so moving the date would change that too. Change it by hand.",
    "not_the_funded_end": "The current end date is not where a funded plan is followed by one without funding.",
    "not_the_advanced_end": "The current end date is not where a plan with the Advanced Fee Discount is followed by "
                            "one without it.",
    "several_plan_parts": "One of the plans has several parts, which the server does not handle.",
    "plan_incomplete": "One of the plans lacks an id needed to copy it.",
    "passes_another_plan": "The new end date reaches past the next plan, where another change starts. Change it by "
                           "hand.",
    "actual_end_unclear": "The child's end date and the last plan's end differ in Famly, and the new end date "
                          "reaches them. Make them match, then queue it again.",
    "invoices_unreadable": "The child's Famly invoices could not all be read, so what has been invoiced is unknown.",
    "bill_payer_missing": "The child has no bill payer in Famly, so what has been invoiced is unknown.",
    "invoices_gap": "A month of the next plan has no open Famly invoice although a later month has one. Check the "
                    "child's invoices, then queue it again or change it by hand.",
    "child_ends_before": "The child's end in Famly is on or before the current end date, so there is nothing to "
                         "extend. Check the child's end date.",
    "preview_differs": "Famly's preview of the new plan has other days, funding, discounts or products than asked.",
    "invoices_before_famly": "The next plan starts before January 2027 and Famly shows no invoice for it, but those "
                             "months may have been invoiced in Xero. Change it by hand.",
    "extension_all_invoiced": "Every month up to the new end date is already invoiced at the old price. Nothing to "
                              "change in the plans: decide on a credit.",
    "shorter_end_invoiced": "The new end date is earlier, and months after it are already invoiced. Change it by "
                            "hand.",
    "shorter_end_refused": "The new, earlier end date is today, or on or before the plan's own start, or after the "
                           "child's end.",
    "funded_plan_has_products": "The funded plan has booked products (e.g. meals), which are charged twice, and extending "
                                "it would carry them on. Remove them in Famly, then queue the change again.",
    "advance_shorter": "The new end date is earlier than the current one. Fewer months earn another discount, so change it "
                       "by hand and decide on a refund.",
    "advance_not_whole_months": "The new advanced fee period does not start on the 1st and end on the last day of a "
                                "month (or the child's actual end cuts it short).",
    "advance_months_no_rate": "The months paid for in advance are not 3, 6, 9 or 12 (counted from the first month not "
                              "already invoiced), so there is no set discount.",
    "advance_discount_unclear": "The current plan's Advanced Fee Discount is not one clear percentage.",
    "preview_empty": "Famly's preview returned no plan.",
    "preview_dates_differ": "Famly's preview moved the plan dates.",
    "no_change": "Famly already has this leave date, the plan already ends there and no later plan exists.",
}

# After Approve: the commit step's outcomes (nothing is retried; a person checks Famly).
COMMIT_TEXT = {
    "commit_refused": "A safety check stopped the write (the preview expired, the date passed or the child's plans "
                      "changed since the preview). Nothing was written: queue the change again.",
    "commit_failed": "Famly refused the write or it failed. Check the child's plans in Famly before trying again.",
    "read_back_mismatch": "The new plan was sent, but Famly's plans do not read back as expected. Check them in "
                          "Famly.",
    "commit_interrupted": "An earlier write was interrupted. Check the child's plans in Famly.",
    "active_dates_unreadable": "The leave date was sent, but the child's dates could not be read back. Check Famly.",
    "active_dates_not_set": "Famly's child dates do not read back as the leave date. Nothing else was written.",
    "plan_end_failed": "The child's leave date was set and any later plans were deleted (backups in var/plan-backups), "
                       "but the plan's end could not be changed. Set it to the leave date in Famly by hand.",
    "plan_end_unreadable": "The plan's end was sent (any later plans already deleted), but the plans could not be "
                           "read back. Check Famly.",
    "plan_end_not_set": "The plan's end does not read back as the leave date (any later plans were already deleted, "
                        "backups in var/plan-backups). Set it in Famly by hand.",
    "plan_end_read_failed": "The leave date was set and any later plans deleted, but the plans could not be read "
                            "before the plan end was set (nothing sent for it). Set the end in Famly by hand.",
    "plan_end_target_gone": "The leave date was set and any later plans deleted, but the plan to end could not be "
                            "found afterwards. Set its end in Famly by hand.",
    "plans_to_delete_changed": "The plans after the leave date changed since the preview. Nothing was deleted.",
    "plan_delete_failed": "A later plan could not be deleted (backups are in var/plan-backups). Check the plans.",
    "plan_delete_unreadable": "The deletes were sent, but the plans could not be read back. Check Famly.",
    "plan_delete_not_done": "A later plan is still in Famly after its delete. Check the plans.",
    "later_plan_failed": "A plan could not be given the new days; plans before it in the approval may have been "
                         "changed. Check the plans.",
    "later_plan_unreadable": "A later plan's new days were sent, but the plans could not be read back. Check Famly.",
    "funded_products_booked": "The plan was saved, but it is funded and has booked products (e.g. meals), which would be "
                              "charged twice. Remove them in Famly, and check any plan after it.",
    "end_unreadable": "The change was sent (at least in part), but the plans could not be read back. Check Famly.",
    "end_move_failed": "The next plan's start could not be moved. Check the plans: if it did move after all, the plan "
                       "before it now runs to the new end date (an advanced fee plan at its OLD discount).",
    "end_deletes_changed": "The plans to delete changed at the last moment. Nothing was written.",
    "end_delete_failed": "A later plan could not be deleted (backups in var/plan-backups), and nothing after that "
                         "was written. The child may be left with days not covered by a plan: check Famly now.",
    "end_delete_not_done": "A later plan is still in Famly after its delete. Check the plans.",
    "end_set_failed": "The later plans were deleted (backups in var/plan-backups), but the plan's end could not be "
                      "moved, so the child has days NOT covered by a plan. Fix it in Famly now.",
    "end_create_failed": "The new plan could not be created (any later plans were already deleted, backups in "
                         "var/plan-backups). Check the plans.",
    "end_create_not_set": "The new plan was sent but does not read back as expected. Check the plans.",
    "end_advance_failed": "The plan after it was moved or deleted (backups in var/plan-backups), but the new advanced fee "
                          "plan could not be created. The old plan may now run on at the OLD discount, or the days may "
                          "not be covered. Fix it in Famly now.",
    "end_advance_not_set": "The new advanced fee plan was sent but does not read back as expected. Check the plans.",
    "end_second_create_failed": "The funding or discount was extended, but the plan after the new end date could not "
                                "be created, so it now runs TOO LONG. Fix it in Famly.",
    "end_second_create_not_set": "The funding or discount was extended, but the plan after the new end date does not "
                                 "read back as expected. Check the plans.",
    "end_not_set": "The change was sent, but the plan dates do not read back as approved. Check the plans for a gap "
                   "or an overlap.",
    "end_content_changed": "The plan dates are right, but the days, funding, discounts or products of a plan read "
                           "back differently from before. Check the plans.",
    "later_plan_not_set": "A later plan does not read back with the new days. Later plans after it were NOT changed.",
}


def _name(name: str, deal_id: str) -> str:
    return f"{name or 'Child'} (deal {deal_link(deal_id)})"


def money(value) -> str:
    try:
        return f"£{float(value):,.2f}"
    except (TypeError, ValueError):
        return "unknown"


def days_text(days: dict) -> str:
    return ", ".join(f"{DAY_SHORT.get(day, day)} {SLOT_TEXT.get(slot, slot)}" for day, slot in days.items())


DAY_NAME = {"MONDAY": "Monday", "TUESDAY": "Tuesday", "WEDNESDAY": "Wednesday", "THURSDAY": "Thursday",
            "FRIDAY": "Friday"}
SLOT_LABEL = {"morning": "Morning", "afternoon": "Afternoon", "full_day": "Full Day", "none": "None"}


def slot_label(value) -> str:
    """HubSpot's own labels; a day booking two sessions reads "Morning + Afternoon"."""
    parts = str(value or "none").split("+")
    return " + ".join(SLOT_LABEL.get(part, part.replace("_", " ").title()) for part in parts)


def _period(start, to) -> str:
    """'From 04/01/2027 to 31/01/2027' (to is Famly's exclusive end, so the last day is the day before)."""
    text = f"From {fmt_date(start)}"
    try:
        last = date.fromisoformat(str(to)[:10]) - timedelta(days=1) if to else None
    except ValueError:
        last = None
    return text + (f" to {fmt_date(last.isoformat())}" if last else " (no end date)")


def _day_lines(old: dict, new: dict) -> list[str]:
    return [f"- {DAY_NAME.get(day, day)}: {slot_label(old.get(day) if old else '?')} -> {slot_label(new.get(day))}"
            for day in DAY_NAME if day in new]


def gate_text(name: str, deal_id: str, change, proposal) -> str:
    """One block per plan period: each weekday as old -> new (the same value when unchanged), then the monthly
    estimate before and after (Famly's preview)."""
    data = change.data or {}
    new_days = data.get("days") or {}
    old_by_plan = {item.get("plan_id"): item.get("old_days") for item in data.get("later_plans") or []}
    later = list(getattr(proposal, "later", None) or [])
    first_to = proposal.new_to
    if later and proposal.new_to is None and later[0].get("from") == data.get("start_date"):
        first_to = later.pop(0).get("to")                    # the plan starting on the change date, edited in place
    lines = [f"*Change of hours* for {_name(name, deal_id)}", "", f"*{_period(data.get('start_date'), first_to)}*"]
    lines += _day_lines(data.get("old_days") or {}, new_days)
    lines.append(f"Monthly estimate: {money(proposal.old_estimate)} -> {money(proposal.new_estimate)} (Famly preview)")
    for item in later:
        lines += ["", f"*Later period: {_period(item.get('from'), item.get('to'))}*"]
        lines += _day_lines(old_by_plan.get(item.get("planId")) or {}, new_days)
        lines.append(f"Monthly estimate: {money(item.get('oldEstimate'))} -> {money(item.get('newEstimate'))} "
                     "(Famly preview)")
    lines.append("")
    lines += [f"Note: {n}" for n in proposal.notes] + [f"Warning: {w}" for w in proposal.warnings]
    lines.append("Approve to write the new days to Famly from the change date"
                 + (" (every later period included)." if later else "."))
    return "\n".join(lines)


def leave_gate_text(name: str, deal_id: str, proposal) -> str:
    lines = [f"*Leave date* for {_name(name, deal_id)}",
             f"Last day: {fmt_date(proposal.current_end) if proposal.current_end else 'none'} now, "
             f"{fmt_date(proposal.leave_date)} after the change",
             f"Reasons: {', '.join(proposal.reasons) or 'none ticked'} (Famly reason \"Other\", these in its note)"]
    if proposal.edit_needed:
        old = fmt_date(proposal.old_to) if proposal.old_to else "open"
        lines.append(f"Plan `{proposal.plan_id}` end: {old} now, {fmt_date(proposal.new_to)} after "
                     "(Famly's end date, the first day not covered)")
        if "extended" in proposal.notes:
            lines.append("⚠️ The leave date is after this plan's end: the plan is EXTENDED to cover the days up to "
                         "the leave date (they will be billed).")
        if "products_removed" in proposal.notes:
            lines.append(f"⚠️ {DOUBLED_NOTE}")
    if proposal.delete_ids:
        lines.append(f"Plans DELETED (they start after the leave date): {', '.join(proposal.delete_ids)}")
        if proposal.edit_needed:
            lines.append("The deletes run first; Famly previews the plan end just before it is saved (it cannot "
                         "while the later plans exist).")
    lines.append("Approve to write the leave date to Famly, change the plan end and delete the later plans.")
    return "\n".join(lines)


_WITH = {"funding_reconfirmation": ("Funded", "Not funded"),
         "advanced_fee_extension": ("With the Advanced Fee Discount", "Without the Advanced Fee Discount")}


def percent(rate) -> str:
    return f"{float(rate) * 100:g}%"


def _month(text: str) -> str:
    return date.fromisoformat(f"{text}-01").strftime("%B %Y")


def _covers(start: date, to: date) -> str:
    """'January 2027 to June 2027' (`to` exclusive)."""
    return f"{start.strftime('%B %Y')} to {(to - timedelta(days=1)).strftime('%B %Y')}"


NO_ESTIMATE = ("no single estimate in Famly",
               "⚠️ No total: Famly gives no single estimate for at least one month. Work it out from the plan.")
NOT_YET = ("known once the plans are in Famly",
           "No total yet: Famly cannot preview past a plan that is to be deleted. The invoice request will show it.")


def month_lines(months: list, missing: tuple[str, str] = NO_ESTIMATE) -> list[str]:
    """One line per month, then the total; no total when a month has no estimate."""
    total = extend.months_total(months)
    lines = [f"- {_month(month)}: {money(amount) if amount is not None else missing[0]}"
             for month, amount in months]
    return lines + [f"*Total: {money(total)}*" if total is not None else
                    missing[1]]


def advance_invoice_text(name: str, deal_id: str, advance, tag: str = "") -> str:
    """Asks for the advanced fee invoice, once the new plan is in Famly. `advance`: extend.Advance or None."""
    lines = [f"{tag} 🧾 *Advanced fee invoice to create* for {_name(name, deal_id)}".strip(), f"HubSpot deal ID: {deal_id}"]
    if advance is None:
        return "\n".join(lines + ["⚠️ The figures could not be read. Take the months and amounts from the new plan in "
                                  "Famly."])
    lines += [f"Covers: {_covers(advance.start, advance.to)} ({len(advance.months)} months)",
              f"Advanced Fee Discount: {percent(advance.rate)}", "Plan estimate for each month:"]
    lines += month_lines(advance.months)
    lines.append("The discount is already taken off these amounts: do not take it off again.")
    if not advance.read:
        lines.append("⚠️ These are the approved figures: the saved plan could not be read back. Check them in Famly.")
    elif extend.months_total(advance.approved) is None and extend.months_total(advance.months) is not None:
        lines.append("Note: this total was not known when the extension was approved. Check it before invoicing.")
    elif advance.months != advance.approved and extend.months_total(advance.approved) is not None:
        lines.append(f"⚠️ The approval showed a total of {money(extend.months_total(advance.approved))}. Check the plan in "
                     "Famly before invoicing.")
    return "\n".join(lines)


def deal_dates(kind: str, request) -> list[str]:
    """The deal's dates once the change is applied, one line each."""
    end = fmt_date(request.new_end.isoformat())
    if kind == "advanced_fee_extension":
        return [f"- Advanced Fee Discount End Date: {end}"]
    funding_end = fmt_date(request.new_funding_end.isoformat()) if request.new_funding_end else "unknown"
    return [f"- Funding End Date: {funding_end}", f"- Grace Period End date: {end}",
            f"- Funding Reconfirmation Due Date: {funding_end}"]


def _by_hand(name: str, deal_id: str, kind: str, request, why: str) -> str:
    lines = [f"⚠️ *{KIND_TITLE[kind]}* for {_name(name, deal_id)} is in Famly, but {why}."]
    if request is not None:
        lines += ["Approved dates:"] + deal_dates(kind, request)
    lines.append("Check these dates on the deal, then clear the request fields and their approval, unless they now hold a NEW "
                 "request.")
    return "\n".join(lines)


def dates_not_copied_text(name: str, deal_id: str, kind: str, request) -> str:
    return _by_hand(name, deal_id, kind, request, "the deal's dates could not be checked or were changed after the "
                    "preview, so the server did not copy them")


def dates_failed_text(name: str, deal_id: str, kind: str, request) -> str:
    return _by_hand(name, deal_id, kind, request, "the deal could not be updated. Set its Famly status to `applied` "
                    "too")


def extend_gate_text(name: str, deal_id: str, request, proposal) -> str:
    """The new end date, then one block per plan period after the change with Famly's monthly estimate."""
    d = proposal.decision
    lines = [f"*{KIND_TITLE[request.kind]}* for {_name(name, deal_id)}",
             f"End date: {fmt_date(request.current_end.isoformat())} now, {fmt_date(request.new_end.isoformat())} "
             "after the change", ""]
    for item in proposal.periods:
        label = _WITH[request.kind][1 if item["what"] == "next" else 0]
        if "rate" in d and item["what"] != "next":
            label += f" ({percent(d['rate'] if item['what'] == 'new' else d['oldRate'])})"
        lines.append(f"- {_period(item['from'], item['to'])}: {label}, {money(item['estimate'])} a month "
                     f"({item['change']})")
    if d["copyFrom"]:
        lines += ["", f"⚠️ {_period(d['boundary'], d['copyFrom'])} is already invoiced at the old price and is NOT "
                      "changed. Decide whether the family is owed a credit."]
    if d["deleteIds"]:
        lines += ["", f"Plans DELETED (backed up first): {', '.join(f'`{i}`' for i in d['deleteIds'])}"]
    lines.append("")
    lines += [f"Note: {n}" for n in proposal.notes] + [f"Warning: {w}" for w in proposal.warnings]
    if request.kind == "advanced_fee_extension":
        lines += [f"Paid in advance: {_covers(date.fromisoformat(d['advanceFrom']), date.fromisoformat(d['advanceTo']))} "
                  f"({d['months']} months), discount {percent(d['oldRate'])} now, {percent(d['rate'])} for these months"]
        cut = d["deleteIds"] and d["nextTo"] and d["nextTo"] < d["advanceTo"]
        lines += month_lines(proposal.months, NOT_YET if cut else NO_ESTIMATE)
        lines += ["The request to create the invoice is posted once the plans are in Famly. The deal's discount and start "
                  "date are NOT changed.", ""]
    lines += ["On the deal, once it is in Famly (the request fields are cleared):"] + deal_dates(request.kind, request)
    lines += ["", "Approve to write this to Famly."]
    return "\n".join(lines)


def applied_text(name: str, deal_id: str, kind: str = "change_of_hours") -> str:
    text = f"✅ *{KIND_TITLE.get(kind, kind)}* for {_name(name, deal_id)} was written to Famly and read back."
    return f"{text}\nThe request to create the invoice follows." if kind == "advanced_fee_extension" else text


def commit_hold_text(name: str, deal_id: str, code: str, kind: str = "change_of_hours") -> str:
    return (f"⚠️ *{KIND_TITLE.get(kind, kind)}* for {_name(name, deal_id)} was approved but not applied:\n"
            f"• {COMMIT_TEXT.get(code, code)}")


def status_failed_text(name: str, deal_id: str, value: str, kind: str = "change_of_hours") -> str:
    return (f"⚠️ Could not set the deal's Famly {KIND_TITLE.get(kind, kind).lower()} status to `{value}` for {_name(name, deal_id)}. "
            "Set it by hand.")


def hold_text(name: str, deal_id: str, kind: str, codes: list[str]) -> str:
    reasons = "\n".join(f"• {HOLD_TEXT.get(c, c)}" for c in codes)
    return f"⚠️ *{KIND_TITLE.get(kind, kind)}* for {_name(name, deal_id)} was not sent for approval:\n{reasons}"
