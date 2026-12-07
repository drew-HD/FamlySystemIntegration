"""Slack text for plan changes. Child names are allowed in Slack (with the deal link); never phone numbers,
addresses or dates of birth. Nothing here is logged."""

from datetime import date, timedelta

from actions.adhoc.messages import deal_link
from integrations.slack import fmt_date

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
    if proposal.delete_ids:
        lines.append(f"Plans DELETED (they start after the leave date): {', '.join(proposal.delete_ids)}")
        if proposal.edit_needed:
            lines.append("The deletes run first; Famly previews the plan end just before it is saved (it cannot "
                         "while the later plans exist).")
    lines.append("Approve to write the leave date to Famly, change the plan end and delete the later plans.")
    return "\n".join(lines)


def applied_text(name: str, deal_id: str, kind: str = "change_of_hours") -> str:
    return f"✅ *{KIND_TITLE.get(kind, kind)}* for {_name(name, deal_id)} was written to Famly and read back."


def commit_hold_text(name: str, deal_id: str, code: str, kind: str = "change_of_hours") -> str:
    return (f"⚠️ *{KIND_TITLE.get(kind, kind)}* for {_name(name, deal_id)} was approved but not applied:\n"
            f"• {COMMIT_TEXT.get(code, code)}")


def status_failed_text(name: str, deal_id: str, value: str) -> str:
    return (f"⚠️ Could not set the deal's Famly change of hours status to `{value}` for {_name(name, deal_id)}. "
            "Set it by hand.")


def hold_text(name: str, deal_id: str, kind: str, codes: list[str]) -> str:
    reasons = "\n".join(f"• {HOLD_TEXT.get(c, c)}" for c in codes)
    return f"⚠️ *{KIND_TITLE.get(kind, kind)}* for {_name(name, deal_id)} was not sent for approval:\n{reasons}"
