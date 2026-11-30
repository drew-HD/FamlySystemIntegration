# Overnight runs 2026-12-01

## plan-update (branch plan-update, fakes only, not run live)
- Built `actions/plan_update` (runner, store, cli, web): update an existing plan from a date by creating a NEW plan copied from the plan in force with only the new days and/or funding changed; Famly ends the old plan on that date (`to` exclusive). Entry point for change of hours: `propose -> approve -> commit`. CLI `plan-update preview|approve|reject|commit|show`, webhook `plan_update_preview` (preview only). Switches PLAN_UPDATE_MODE (default off), PLAN_UPDATE_ALLOWED_CHILD_IDS (no `*`), PLAN_UPDATE_STORE_PATH. Commit path untouched (runner.commit called, not changed).
- Files: actions/plan_update/{runner,store,cli,web}.py, tests/test_plan_update.py, docs/plans/plan-update.md, one line each in main.py and web_registry.py.
- Tests: test_plan_update 19 OK; full suite 2784 OK (1 skipped).
- Open for Drew: probe on a test child whether Famly trims the old plan when the new plan has an explicit `to` (only seen with open-ended chains) and whether oldPlanId is needed; funding EXTENDED needs a later plan's start moved (edit/delete, not built; refused now); new days with later funding-split plans are refused (chain per plan?); Slack approval buttons and re-rounding not built.
- Unsure: funded-hours cap of 30/week as a hard error; old rounding adjustments are dropped rather than carried. No HubSpot calls were needed.
