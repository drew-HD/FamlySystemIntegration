# Change of hours (branch change-of-hours, off plan-update; fakes only, not run live)

When a manager sets a deal's `change_of_hours_approval` to Yes, the child's Famly plan should change to the new days from `change_of_hours_start_date`. This builds `actions/change_of_hours` on plan-update's entry point (`propose` -> `approve` -> `commit`), so the old plan is never edited: a new plan starts on the date and Famly ends the old one there (`to` exclusive).

- Webhook `change_of_hours_enqueue` ({"dealId"}), routed and authenticated like `deposit_enqueue`; enqueue only. Jobs in var/change_of_hours_jobs.sqlite3 (ids, dates, hash only; one active job per deal).
- `change-of-hours-worker` (cron, e.g. every 10 min) reads the deal (READ only: `change_of_hours_approval` Yes/No, `change_of_hours_start_date`, `monday__change_of_hours_`..`saturday__change_of_hours_` Morning/Afternoon/Full Day/None, `famly_childid`), maps each slot into the SAME session family as the plan in force (one branch of session_catalogue.json), calls `plan_update.propose`, posts Slack Approve/Reject (child id, deal link, old vs new days, monthly estimate; no names).
- Approve -> worker re-reads the deal (approval still Yes, date and days unchanged) -> `plan_update.commit` with all its guards. Result posted to Slack; needs_attention / failed never retried.
- Holds (nothing written): approval not Yes, no child id, bad/missing date, blank weekday (Saturday blank = none), unknown value, no days, session family unknown/ambiguous, every PlanUpdateError (past date, date on the plan's start, a later funding-split plan, unknown session), expired preview.
- Switch: CHANGE_OF_HOURS_MODE off|dry|live (default off; dry = preview + Slack notice, never commits), CHANGE_OF_HOURS_STORE_PATH. Live also needs PLAN_UPDATE_MODE=live, COMMIT_ENABLED and the child in PLAN_UPDATE_ALLOWED_CHILD_IDS.
- Commands: `change-of-hours-enqueue --deal-id`, `change-of-hours-worker`, `change-of-hours-status`. Read-only HubSpot helper `HubSpotClient.get_change_of_hours_deal`.
- HubSpot workflow for Drew to create: Deals, enrol when `change_of_hours_approval` is Yes (re-enrol on), action Send webhook POST to the intake URL with `action=change_of_hours_enqueue`, `dealId` = record id, same auth as `deposit_enqueue`.
- Tested in tests/test_change_of_hours.py (17 tests, fake HubSpot/Famly/Slack): input parsing and epoch dates, session family, preview/approve/commit once, double click and stale nonce, deal changed after preview, every plan_update guard, date passed, Famly plans changed, read-back mismatch, expired preview, holds, dry/off modes, webhook and router.

Open questions for Drew:
1. The approval value is `Yes` (not "Approved"). Are these properties on the operations deal (with `famly_childid`)? Should `change_of_hours_dpw` be checked against the days?
2. Same session family assumed (funded/meals variant unchanged). If a change of hours also changes funding or meals, refuse as now, or read the deal's funded/meals properties?
3. Funding-split children (a later plan exists) are held: plan-update cannot yet chain one update per plan. Also the plan-update probe questions (does Famly trim the old plan with an explicit `to`) must be answered before live.
4. Should the worker write a status back to HubSpot (e.g. famly_plan_status), and should a held job get a Retry button?
