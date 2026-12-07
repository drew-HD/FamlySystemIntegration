"""Slack text for plan changes. Child names are allowed in Slack (with the deal link); never phone numbers,
addresses or dates of birth. Nothing here is logged."""

from actions.adhoc.messages import deal_link
from integrations.slack import fmt_date

KIND_TITLE = {"change_of_hours": "Change of hours", "funding_reconfirmation": "Funding reconfirmation",
              "advanced_fee_extension": "Advanced fee extension"}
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
}

# After Approve: the commit step's outcomes (nothing is retried; a person checks Famly).
COMMIT_TEXT = {
    "commit_refused": "A safety check stopped the write (the preview expired, the date passed or the child's plans "
                      "changed since the preview). Nothing was written: queue the change again.",
    "commit_failed": "Famly refused the write or it failed. Check the child's plans in Famly before trying again.",
    "read_back_mismatch": "The new plan was sent, but Famly's plans do not read back as expected. Check them in "
                          "Famly.",
    "commit_interrupted": "An earlier write was interrupted. Check the child's plans in Famly.",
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


def gate_text(name: str, deal_id: str, change, proposal) -> str:
    lines = [f"*Change of hours* for {_name(name, deal_id)}",
             f"From {fmt_date(change.data.get('start_date'))}: {days_text(change.data.get('days') or {})}",
             f"Monthly estimate: {money(proposal.old_estimate)} now, {money(proposal.new_estimate)} after the change "
             "(Famly preview)"]
    if proposal.new_to:
        lines.append(f"The new plan ends {fmt_date(proposal.new_to)} (Famly's end date, the first day not covered).")
    lines += [f"Note: {n}" for n in proposal.notes] + [f"Warning: {w}" for w in proposal.warnings]
    lines.append("Approve to write the new plan to Famly from the change date.")
    return "\n".join(lines)


def applied_text(name: str, deal_id: str) -> str:
    return f"✅ *Change of hours* for {_name(name, deal_id)} was written to Famly and read back."


def commit_hold_text(name: str, deal_id: str, code: str) -> str:
    return (f"⚠️ *Change of hours* for {_name(name, deal_id)} was approved but not applied:\n"
            f"• {COMMIT_TEXT.get(code, code)}")


def status_failed_text(name: str, deal_id: str, value: str) -> str:
    return (f"⚠️ Could not set the deal's Famly change of hours status to `{value}` for {_name(name, deal_id)}. "
            "Set it by hand.")


def hold_text(name: str, deal_id: str, kind: str, codes: list[str]) -> str:
    reasons = "\n".join(f"• {HOLD_TEXT.get(c, c)}" for c in codes)
    return f"⚠️ *{KIND_TITLE.get(kind, kind)}* for {_name(name, deal_id)} was not sent for approval:\n{reasons}"
