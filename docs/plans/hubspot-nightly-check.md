# Plan: hubspot-nightly-check (read-only nightly HubSpot funding/date/fee check)

Context: Famly plans are priced from HubSpot deal properties, and staff change funding dates and hours after the plan is made, or the funding workflow leaves figures that cannot be right (deal 40977684792: hours cut to ~12.7 a month by hand, Funding Amount still £343.40 from the old 42.5 h, so ~£27 an hour). This check reads open Operations deals nightly and posts a Slack list modelled on the registry-refresh issue list; it writes nothing to HubSpot or Famly.

Changes:
- `actions/hubspot_check/{runner.py,cli.py}`, registered in main.py as `hubspot-nightly-check [--dry-run]`; uses the audit's ReadOnlyHubSpot (GET + deal search only).
- Properties (checked in HubSpot): funding_start_date, funding_end_date, funding_amount, funded_hours_per_month, n15_or_30_hour_funding, actual_start_date_1, end_date, famly_plan_status; one history GET (propertiesWithHistory) per deal with any funding field.
- Codes: funding_dates_changed_since_plan (value now differs from the value when famly_plan_status last became plan_created), funding_start_before_start, funding_end_before_funding_start, funding_start_after_leave, funding_dates_missing, funding_without_hours, funded_hours_over_entitlement (15 h = 47.5/month, 30 h = 95), funding_rate_implausible (amount per funded hour outside £8-£20; live deals sit at ~£11-£16), funding_amount_stale (hours changed after the amount was calculated).
- Slack: full list nightly, grouped by issue with how to fix, child name + deal link, new ones marked (state in var/hubspot_check_state.json, HUBSPOT_CHECK_STATE_PATH); closed stages left out; CSV (ids and codes, no names) in reports/. Dry run prints the message, no Slack, no state.

Tests: tests/test_hubspot_check.py, 8 tests on fakes (dates, fees, changed-after-plan, stale amount, Slack grouping/new mark, closed stages, dry run, failed search).

Cron (03:00 London, after registry-refresh): `0 3 * * * cd /home/drew/famly && flock -n /tmp/hubspot_check.lock /home/drew/famly/venv/bin/python main.py hubspot-nightly-check >> logs/hubspot_check.log 2>&1` under `CRON_TZ=Europe/London`.

Open questions for Drew: is £8-£20 per funded hour the right band (or per site)? Should start-date (actual_start_date_1) and day changes after the plan also be flagged? Should funding that has ended (funding_end_date in the past) still showing a Funding Amount be listed? "Funded Days per Week" (funding_hours_per_week) looks mislabelled; not used. ~300 history GETs a night: acceptable?
