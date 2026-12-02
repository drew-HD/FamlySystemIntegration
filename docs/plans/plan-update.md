# Plan update (branch plan-update; fakes only, not run live)

Staff need to change a child's EXISTING Famly plan from a date (new days, funding hours/types changed, funding start moved earlier); today we can only create plans. This adds `actions/plan_update`: it copies the plan in force on the date into a NEW plan from that date with only the asked-for changes, and lets Famly end the old plan there (the same join create_timeline relies on; `to` is exclusive), so nothing is edited or deleted.

- Entry point (change of hours builds on it): `runner.propose(UpdateRequest(child_id, effective_date, sessions=[SessionChoice], funding=FundingChange))` -> preview stored in var/plan_updates.sqlite3 (ids only) -> `approve(update_id, user)` -> `commit(update_id, confirm=True)`.
- CLI `plan-update preview|approve|reject|commit|show`; webhook action `plan_update_preview` (preview only, no Slack message yet).
- Switches: PLAN_UPDATE_MODE off|dry|live (default off; dry = preview only), PLAN_UPDATE_STORE_PATH. COMMIT_ENABLED must also be true. No allow-list (Drew, 2026-12-01).
- Step 1 (2026-12-01): `editor.py` edits a FUTURE plan in place (Famly's save PUT, previewed first); moving its `from` moves the previous plan's `to` (Drew). No deletes. `plan-update-probe --site S --step list|move-start [--plan-id --new-from] [--confirm]` on the test children confirms it live.
- Hard errors: past date, date on/before the plan's own start, no or two plans in force, new days while a later plan exists, more than one plan part, unknown session/day, duplicate booking, no funding method, funded hours outside 0-30, Famly's preview moving the dates. Old rounding adjustments are dropped (approver told).
- Commit guards (nothing sent): mode live, COMMIT_ENABLED, confirm, approved and within 96 h, date not passed, child's plans unchanged since the preview (fingerprint), atomic claim; never retried. Write via `plan_write.runner.commit` (called, not changed). Read-back: old plan must end on the date and one new plan run to the expected end, else needs_attention.
- Tested in tests/test_plan_update.py (19 tests, fake Famly that trims like the real one): body, dates, inputs, every write guard, double click, failed write, read-back mismatch, web.

Open questions for Drew:
1. Probe on a test child first: does Famly trim the old plan when the new plan has an explicit `to` (only seen with open-ended chains)? Does it need oldPlanId/replaceOldPlan?
2. Funding EXTENDED (the next plan must start later) needs an existing plan's start moved: an edit or delete, not built. Same for new days when later (funding-split) plans exist: chain one update per plan, or refuse as now?
3. Slack approval message/buttons for updates (the approve step is CLI only now); re-rounding of the new plan (auto_round) after the update.
