"""What to do with one ad hoc child's leave date and "Ad Hoc Only" tag (Drew, 2026-12-16). Pure: no reads, no writes.

A child WITH a plan active now or in the future: the tag is removed if they carry it; their leave date is never touched.

Otherwise only a child with NO plan active now or in the future, and an approved ad hoc session after their last plan ended
(any session if they never had a plan). For them:
  tag         added when missing, whether or not they had a plan before.
  leave date  had a plan before: set to the last ad hoc day when it is blank or earlier than that day.
              never had a plan: kept blank; once nothing is booked ahead (pending requests count) and the last session
              was more than IDLE_DAYS ago, set to the last session; a leave date BEFORE a booked session is removed.
A leave date later than the last session is never brought forward. Anything unclear is an issue for a person.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

IDLE_DAYS = 60

# issues (a person looks; nothing is written for that part)
PLAN_AND_LATER_SESSION = "session_after_leave_date_with_plan"
AWAITING_PLAN = "nursery_deal_without_plan"
NOT_IN_REGISTRY = "not_in_registry"
NO_TAG = "nursery_has_no_single_tag"
NO_START = "no_start_date"
BEFORE_START = "session_before_start_date"


@dataclass
class Facts:
    start: date | None
    end: date | None
    plans: list                      # (from, to) dates; `to` is EXCLUSIVE, None = open-ended
    approved: list                   # approved ad hoc session days
    pending: list = field(default_factory=list)
    tagged: bool | None = False      # None = the nursery has no single "Ad Hoc Only" tag
    operations_deal: bool | None = False   # the registry links an operations deal; None = child not in the registry


@dataclass
class Decision:
    tag: bool = False
    untag: bool = False
    set_end: date | None = None
    clear_end: bool = False
    issues: list = field(default_factory=list)

    @property
    def changes(self) -> bool:
        return bool(self.tag or self.untag or self.set_end or self.clear_end)


def decide(facts: Facts, today: date) -> Decision:
    out = Decision()
    last_days = [to - timedelta(days=1) if to else None for _, to in facts.plans]
    if any(last is None or last >= today for last in last_days):
        out.untag = bool(facts.tagged)
        if facts.end and facts.approved and max(facts.approved) > facts.end:
            out.issues.append(PLAN_AND_LATER_SESSION)
        return out
    plan_end = max(last_days) if last_days else None
    sessions = [d for d in facts.approved if plan_end is None or d > plan_end]
    if not sessions:
        return out
    if plan_end is None and facts.operations_deal is not False:
        # a nursery child whose plan is not in Famly yet, or one we cannot tell: never tagged
        out.issues.append(AWAITING_PLAN if facts.operations_deal else NOT_IN_REGISTRY)
        return out
    out.tag = facts.tagged is False
    if facts.tagged is None:
        out.issues.append(NO_TAG)
    last = max(sessions)
    if facts.start is None:
        out.issues.append(NO_START)
        return out
    if last < facts.start:
        out.issues.append(BEFORE_START)
        return out
    idle = (today - max([last, *facts.pending])).days > IDLE_DAYS
    late = facts.end is not None and facts.end < last
    if plan_end is not None:
        if facts.end is None or late:
            out.set_end = last
    elif idle and (facts.end is None or late):
        out.set_end = last
    elif late:
        out.clear_end = True
    return out
