"""Change of hours: a HubSpot-approved change of days becomes a new Famly plan from the change's start date.

FLOW
    HubSpot workflow (change_of_hours_approval = Yes) -> webhook `change_of_hours_enqueue` (enqueue only)
    -> worker: read the deal (READ only) -> build the new days -> plan_update.propose (Famly PREVIEW only)
    -> Slack Approve / Reject -> worker: re-read the deal, plan_update.commit (all its write guards).

DEAL PROPERTIES (read-only; names checked against HubSpot 2026-12-01)
    change_of_hours_approval     enumeration Yes | No; only `Yes` proceeds
    change_of_hours_start_date   date; the new plan starts here (Famly `to` exclusive: the old plan ends here)
    monday__change_of_hours_ .. friday__change_of_hours_   Morning | Afternoon | Full Day | None
    saturday__change_of_hours_   Morning | None (blank = no Saturday)
    famly_childid                the Famly child (never guessed)

NEW SESSIONS. The slot (Morning / Afternoon / Full Day) is resolved in the SAME session family as the plan in
force: every booked session of that plan must sit in one branch of reference/session_catalogue.json (one
institution, funded variant or non-funded), and the new slots are taken from that branch. Anything else
(a session not in the catalogue, sessions from two branches, a slot the branch lacks) is a hard error: a
guessed session would misprice the plan.

HARD ERRORS (job held, nothing written): approval not Yes, no child id, no or bad start date, a blank or
unknown weekday value, no day booked, the session family not found, and every PlanUpdateError (past date,
date on the plan's start, a later plan that would keep the old days, ...).

WRITES. Only through plan_update.commit, and only when CHANGE_OF_HOURS_MODE=live (default off) AND every
plan_update guard passes (PLAN_UPDATE_MODE=live, COMMIT_ENABLED, PLAN_UPDATE_ALLOWED_CHILD_IDS, the Slack
approval, fingerprint). Before the commit the deal is read again: approval must still be Yes and the start
date and days unchanged (hash), else held. Never retried.

Logs carry job, deal, child and update ids only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable

from actions.plan_update import runner as pu
from actions.read_child_plans import runner as read_child_plans
from integrations import session_catalogue

from . import store

logger = logging.getLogger(__name__)

MODE_OFF, MODE_DRY, MODE_LIVE = "off", "dry", "live"

APPROVAL_PROPERTY = "change_of_hours_approval"
START_PROPERTY = "change_of_hours_start_date"
CHILD_PROPERTY = "famly_childid"
DAY_PROPERTIES = {
    "MONDAY": "monday__change_of_hours_", "TUESDAY": "tuesday__change_of_hours_",
    "WEDNESDAY": "wednesday__change_of_hours_", "THURSDAY": "thursday__change_of_hours_",
    "FRIDAY": "friday__change_of_hours_", "SATURDAY": "saturday__change_of_hours_",
}
OPTIONAL_DAYS = ("SATURDAY",)
DEAL_PROPERTIES = (APPROVAL_PROPERTY, START_PROPERTY, CHILD_PROPERTY, *DAY_PROPERTIES.values())
SLOTS = {"morning": "morning", "afternoon": "afternoon", "full day": "full_day"}
SLOT_LABELS = {"morning": "Morning", "afternoon": "Afternoon", "full_day": "Full Day"}


def mode() -> str:
    raw = (os.environ.get("CHANGE_OF_HOURS_MODE") or "").strip().lower()
    if raw in (MODE_DRY, MODE_LIVE):
        return raw
    if raw not in ("", MODE_OFF):
        logger.error("CHANGE_OF_HOURS_MODE=%r is not off, dry or live; treating it as off", raw)
    return MODE_OFF


class Hold(Exception):
    """The job must stop for a person. Nothing was written."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


# --------------------------------------------------------------------------- the deal's inputs
@dataclass
class Inputs:
    child_id: str
    start: date
    slots: dict  # day -> slot key ("morning" | "afternoon" | "full_day"); days with no session left out

    def digest(self) -> str:
        data = [self.child_id, self.start.isoformat(), sorted(self.slots.items())]
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def _parse_date(value: Any) -> date:
    text = str(value or "").strip()
    if not text:
        raise Hold("start_date_missing", f"{START_PROPERTY} is empty")
    if text.isdigit():  # HubSpot can send a date as epoch ms at midnight UTC
        moment = datetime.fromtimestamp(int(text) / 1000, tz=timezone.utc)
        if (moment.hour, moment.minute, moment.second) != (0, 0, 0):
            raise Hold("start_date_bad", f"{START_PROPERTY} is not a whole day")
        return moment.date()
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise Hold("start_date_bad", f"{START_PROPERTY} is not a date") from exc


def read_inputs(props: dict) -> Inputs:
    """The approved change from the deal's properties. Hold on anything missing or unknown."""
    if str(props.get(APPROVAL_PROPERTY) or "").strip() != "Yes":
        raise Hold("not_approved", f"{APPROVAL_PROPERTY} is not Yes")
    child_id = str(props.get(CHILD_PROPERTY) or "").strip()
    if not child_id:
        raise Hold("child_id_missing", f"{CHILD_PROPERTY} is empty")
    start = _parse_date(props.get(START_PROPERTY))
    slots = {}
    for day, name in DAY_PROPERTIES.items():
        raw = str(props.get(name) or "").strip()
        if not raw:
            if day in OPTIONAL_DAYS:
                continue
            raise Hold("day_missing", f"{name} is empty")
        if raw.lower() == "none":
            continue
        slot = SLOTS.get(raw.lower())
        if slot is None:
            raise Hold("day_value_unknown", f"{name} has an unknown value")
        slots[day] = slot
    if not slots:
        raise Hold("no_days", "no day has a session")
    return Inputs(child_id, start, slots)


# --------------------------------------------------------------------------- session family
def _branches(catalogue: dict):
    """(label, {slot: session id}) for every institution's non-funded and funded-variant branch."""
    for code, entry in (catalogue.get("institutions") or {}).items():
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("non_funded"), dict):
            yield f"{code}/non_funded", entry["non_funded"]
        for variant, node in (entry.get("funded") or {}).items():
            if isinstance(node, dict):
                yield f"{code}/funded/{variant}", node


def session_family(session_ids: set, catalogue: dict) -> tuple[str, dict]:
    """The one catalogue branch holding every session id the plan in force books."""
    if not session_ids:
        raise Hold("plan_has_no_sessions", "the plan in force books no session")
    matches = [(label, node) for label, node in _branches(catalogue)
               if session_ids <= {str(v).strip() for v in node.values() if v}]
    if len(matches) != 1:
        raise Hold("session_family_unknown" if not matches else "session_family_ambiguous",
                   f"{len(matches)} catalogue branches hold the plan's sessions")
    return matches[0]


def _bookings(plan) -> list:
    if plan.plan_parts:
        return [b for part in plan.plan_parts for b in part.session_bookings]
    return list(plan.session_bookings)


def new_sessions(plan, inputs: Inputs, catalogue: dict) -> tuple[list, dict, str]:
    """(SessionChoice list, old day -> slot label, branch label)."""
    family_label, family = session_family({str(b.session_id) for b in _bookings(plan) if b.session_id}, catalogue)
    reverse = {str(v).strip(): k for k, v in family.items() if v}
    old = {b.day: SLOT_LABELS.get(reverse.get(str(b.session_id)), "?") for b in _bookings(plan)}
    choices = []
    for day, slot in inputs.slots.items():
        session_id = str(family.get(slot) or "").strip()
        if not session_id:
            raise Hold("slot_not_in_family", f"{family_label} has no {slot} session")
        choices.append(pu.SessionChoice(session_id, day))
    return choices, old, family_label


# --------------------------------------------------------------------------- Slack text (ids, dates, slots only)
def _days_text(day_slots: dict) -> str:
    order = list(DAY_PROPERTIES) + ["SUNDAY"]
    items = sorted(day_slots.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 99)
    return ", ".join(f"{d.title()} {s}" for d, s in items) or "none"


def _link(deal_id: str) -> str:
    portal = os.environ.get("HUBSPOT_PORTAL_ID", "").strip()
    return f"<https://app.hubspot.com/contacts/{portal}/record/0-3/{deal_id}|{deal_id}>" if portal else deal_id


def approval_text(deal_id: str, inputs: Inputs, old: dict, proposal, dry: bool) -> str:
    new = {d: SLOT_LABELS[s] for d, s in inputs.slots.items()}
    lines = [("[DRY RUN: nothing will be written] " if dry else "") + "*Change of hours*",
             f"Deal {_link(deal_id)} · child id {inputs.child_id}",
             f"From {inputs.start.strftime('%d/%m/%Y')} (the current plan ends the day before)",
             f"Now: {_days_text(old)}", f"New: {_days_text(new)}",
             f"Monthly estimate: £{proposal.old_estimate} -> £{proposal.new_estimate}"]
    if proposal.new_to:
        lines.append(f"New plan runs to {date.fromisoformat(proposal.new_to).strftime('%d/%m/%Y')} (exclusive)")
    lines += [f"Note: {n}" for n in proposal.notes] + [f"Warning: {w}" for w in proposal.warnings]
    return "\n".join(lines)


# --------------------------------------------------------------------------- worker
class Worker:
    """One pass: preview queued jobs, commit approved ones. Every dependency is injected (fakes in tests)."""

    def __init__(self, hubspot, notifier, *, reader: Callable | None = None, client=None,
                 catalogue_loader: Callable | None = None, update_settings: Callable | None = None,
                 today=None, version: int = pu.PLAN_VERSION):
        self.hubspot, self.notifier, self.client, self.today, self.version = hubspot, notifier, client, today, version
        self.reader = reader or (lambda child_id: read_child_plans.run(child_id, version=version))
        self.catalogue_loader = catalogue_loader or session_catalogue._read
        self.update_settings = update_settings or pu.Settings.from_env

    def run_once(self) -> dict:
        current = mode()
        counts = {"previewed": 0, "committed": 0, "held": 0}
        if current == MODE_OFF:
            return counts
        for job in store.jobs((store.QUEUED,)):
            counts["previewed" if self._preview(job, current) else "held"] += 1
        for job in store.jobs((store.APPROVED,)):
            if current == MODE_LIVE:
                counts["committed" if self._commit(job) else "held"] += 1
        return counts

    def _read(self, deal_id: str) -> Inputs:
        return read_inputs(self.hubspot.get_change_of_hours_deal(deal_id))

    def _hold(self, job, from_status: str, code: str) -> bool:
        store.transition(job.id, from_status, store.HELD, hold_code=code, approval_nonce=None)
        logger.info("CHANGE OF HOURS HELD job=%s deal=%s code=%s", job.id, job.deal_id, code)
        self.notifier.notice(f"⚠️ Change of hours for deal {_link(job.deal_id)} is held: {code}. Nothing was written.")
        return False

    def _preview(self, job, current: str) -> bool:
        try:
            inputs = self._read(job.deal_id)
            result = self.reader(inputs.child_id)
            plan, _ = pu.select_plans(result.plans, inputs.start)
            sessions, old, _ = new_sessions(plan, inputs, self.catalogue_loader())
            settings = pu.Settings(mode="dry") if current == MODE_DRY else self.update_settings()
            proposal = pu.propose(pu.UpdateRequest(inputs.child_id, inputs.start, sessions=sessions),
                                  settings=settings, reader=lambda _c: result, client=self.client,
                                  today=self.today, version=self.version)
        except Hold as exc:
            return self._hold(job, store.QUEUED, exc.code)
        except pu.PlanUpdateError as exc:
            return self._hold(job, store.QUEUED, exc.code)
        except pu.PlanUpdateRefused:
            return self._hold(job, store.QUEUED, "plan_update_mode_off")
        except session_catalogue.SessionCatalogueError:
            return self._hold(job, store.QUEUED, "session_catalogue_unreadable")
        dry = current == MODE_DRY
        text = approval_text(job.deal_id, inputs, old, proposal, dry)
        if dry:
            self.notifier.notice(text)
            store.transition(job.id, store.QUEUED, store.DRY_DONE, child_id=inputs.child_id,
                             effective_date=inputs.start.isoformat(), update_id=proposal.update_id)
            return True
        nonce = secrets.token_hex(8)
        if not store.transition(job.id, store.QUEUED, store.AWAITING_APPROVAL, child_id=inputs.child_id,
                                effective_date=inputs.start.isoformat(), inputs_hash=inputs.digest(),
                                update_id=proposal.update_id, approval_nonce=nonce):
            return False
        ref = self.notifier.gate(text, f"{job.id}:{nonce}")
        store.transition(job.id, store.AWAITING_APPROVAL, store.AWAITING_APPROVAL, slack_ref=ref)
        logger.info("CHANGE OF HOURS PREVIEWED job=%s deal=%s child_id=%s update_id=%s",
                    job.id, job.deal_id, inputs.child_id, proposal.update_id)
        return True

    def _commit(self, job) -> bool:
        if not store.transition(job.id, store.APPROVED, store.COMMITTING):
            return False
        try:
            inputs = self._read(job.deal_id)
        except Hold as exc:
            return self._hold(job, store.COMMITTING, exc.code)
        if inputs.digest() != job.inputs_hash or inputs.child_id != job.child_id:
            return self._hold(job, store.COMMITTING, "deal_changed_since_preview")
        try:
            outcome = pu.commit(job.update_id, confirm=True, settings=self.update_settings(), reader=self.reader,
                                client=self.client, today=self.today, version=self.version)
        except pu.PlanUpdateRefused as exc:
            logger.info("CHANGE OF HOURS REFUSED job=%s reason=%s", job.id, type(exc).__name__)
            return self._hold(job, store.COMMITTING, "write_refused")
        if outcome.status == "committed":
            store.transition(job.id, store.COMMITTING, store.DONE)
            self.notifier.notice(f"✅ Change of hours for deal {_link(job.deal_id)} written: new plan from "
                                 f"{inputs.start.strftime('%d/%m/%Y')}.")
            logger.info("CHANGE OF HOURS DONE job=%s child_id=%s new_plan_id=%s",
                        job.id, job.child_id, outcome.new_plan_id)
            return True
        store.transition(job.id, store.COMMITTING, store.NEEDS_ATTENTION, hold_code=outcome.status)
        self.notifier.notice(f"⚠️ Change of hours for deal {_link(job.deal_id)}: the write was {outcome.status}. "
                             "Check the child's plans in Famly; nothing will be retried.")
        logger.error("CHANGE OF HOURS %s job=%s child_id=%s", outcome.status.upper(), job.id, job.child_id)
        return False
