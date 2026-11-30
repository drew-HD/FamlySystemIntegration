# Overnight runs 2026-12-01

## plan-update (branch plan-update, fakes only, not run live)
- Built `actions/plan_update` (runner, store, cli, web): update an existing plan from a date by creating a NEW plan copied from the plan in force with only the new days and/or funding changed; Famly ends the old plan on that date (`to` exclusive). Entry point for change of hours: `propose -> approve -> commit`. CLI `plan-update preview|approve|reject|commit|show`, webhook `plan_update_preview` (preview only). Switches PLAN_UPDATE_MODE (default off), PLAN_UPDATE_ALLOWED_CHILD_IDS (no `*`), PLAN_UPDATE_STORE_PATH. Commit path untouched (runner.commit called, not changed).
- Files: actions/plan_update/{runner,store,cli,web}.py, tests/test_plan_update.py, docs/plans/plan-update.md, one line each in main.py and web_registry.py.
- Tests: test_plan_update 19 OK; full suite 2784 OK (1 skipped).
- Open for Drew: probe on a test child whether Famly trims the old plan when the new plan has an explicit `to` (only seen with open-ended chains) and whether oldPlanId is needed; funding EXTENDED needs a later plan's start moved (edit/delete, not built; refused now); new days with later funding-split plans are refused (chain per plan?); Slack approval buttons and re-rounding not built.
- Unsure: funded-hours cap of 30/week as a hard error; old rounding adjustments are dropped rather than carried. No HubSpot calls were needed.

## hubspot-nightly-check (branch hubspot-nightly-check)
- Built `hubspot-nightly-check [--dry-run]`: read-only nightly check of open Operations deals (ReadOnlyHubSpot, GET + search only) for funding dates changed since the plan was made (property history vs when famly_plan_status became plan_created), date misalignment (funding before start, end before start, start after leave), and fee inputs that cannot be right (amount with no dates/hours, hours over entitlement, £/funded hour outside £8-£20, amount stale after an hours change). Slack list like registry-refresh (grouped, how to fix, child name + deal link, new marked); CSV with ids only in reports/. Plan + cron line: docs/plans/hubspot-nightly-check.md.
- Files: actions/hubspot_check/{runner,cli}.py, tests/test_hubspot_check.py, one line in main.py. Property names confirmed by HubSpot read-only calls (funding_start_date, funding_end_date, funding_amount, funded_hours_per_month, n15_or_30_hour_funding).
- Tests: test_hubspot_check 8 OK; full suite 2773 OK (1 skipped).
- Deal 40977684792: funded hours were set by hand to 4 and then 12.667 a month after the Funding Amount (£343.40, calculated for 42.5 h) was set, and the amount was not recalculated. The check flags it twice: funding_rate_implausible (about £27 an hour) and funding_amount_stale.
- Open for Drew: is the £8-£20 band right (or per site)? Should start-date or day changes after the plan be flagged too? Should ended funding that still has a Funding Amount be listed? About 300 history GETs a night: OK? Not run live.
