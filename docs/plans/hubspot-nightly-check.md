# Plan: hubspot-nightly-check (nightly HubSpot funding/date check; one HubSpot write: funding start)

Context: Famly plans are priced from HubSpot deal properties, and staff change funding dates and start dates after the plan is made, or leave fee inputs that cannot be right. This check reads open Operations deals nightly and posts a Slack list modelled on the registry-refresh issue list; it writes nothing to HubSpot or Famly.

Changes:
- `actions/hubspot_check/{runner.py,cli.py}`, registered in main.py as `hubspot-nightly-check [--dry-run]`; uses the audit's ReadOnlyHubSpot (GET + deal search only).
- Properties (checked in HubSpot): funding_start_date, funding_end_date, funding_amount, funded_hours_per_month, n15_or_30_hour_funding, actual_start_date_1, end_date, famly_plan_status; one history GET (propertiesWithHistory) per deal whose plan is made (free within the API rate limit).
- Scope: only deals with an entitlement (15 or 30 Hour Funding) and a Funding Start Date; hours follow the entitlement, and no entitlement or no dates means not funded (Drew, 2026-12-01). The start date changed since the plan is checked on every deal with a plan.
- Funding that starts before the child's start date is moved to the start date in HubSpot (the one write, `write_funding_start`; Slack lists them under "Moved the funding start"; the dry run says "Would move"). Our own fix is not reported as a funding date change.
- Issues listed: funding_dates_changed_since_plan, start_date_changed_since_plan (the Famly plan needs updating; plan-update will apply these later), funding_end_before_funding_start, funding_start_after_leave, funding_start_fix_failed. No hours, amount or rate checks.
- Slack: full list nightly, grouped by issue with how to fix, child name + deal link, new ones marked (state in var/hubspot_check_state.json, HUBSPOT_CHECK_STATE_PATH); closed stages left out; CSV (ids and codes, no names) in reports/. Dry run prints the message, no Slack, no state.

Tests: tests/test_hubspot_check.py, 11 tests on fakes (scope, funding start fix live/dry/failed, own fix not re-flagged, writer guard, changed-after-plan, start date changed, Slack grouping/new mark, closed stages, dry run, failed search).

Cron (03:00 London, after registry-refresh): `0 3 * * * cd /home/drew/famly && flock -n /tmp/hubspot_check.lock /home/drew/famly/venv/bin/python main.py hubspot-nightly-check >> logs/hubspot_check.log 2>&1` under `CRON_TZ=Europe/London`.

Decided (Drew, 2026-12-01): no rate band or stale-amount check; ~300 history reads a night is fine; day changes are left to change-of-hours; ended funding with an amount is not listed.
