# Status (current state, not a log)

History: docs/archive/ (status_to_2026-11-18.md, tasks_to_2026-12-04.md, old handovers and reports). Per-pipeline rules and status: docs/pipelines/<name>.md (onboarding, adhoc, deposits, billing-setup, plans, famly-sync, hubspot, registry, xero-sync).
Add new entries as one or two lines, in the pipeline file when there is one. When this file passes 5 KB, move the oldest detail into the archive.

## Live / built (detail in docs/pipelines/)
- Quality check cron: `onboard-quality-check`, read-only, Mon (digest) and Thu, 07:30 London, Slack alerts on new issues, CSV in reports/.
- Reference refresh cron: `reference-refresh`, daily 03:10 London, needs REFERENCE_DIR, validates and backs up before replacing the five generated reference files.
- `sudo restart workers|all` (deploy/restart, installed to /usr/local/bin/restart): restarts every installed famly-*-worker service (all = plus famly-intake) and prints each one's state.
- Test suite guard: tests blank credentials and refuse real network calls (`tests/__init__.py`, `tests/network_guard.py`).
- Worker services (branch worker-services, 2026-12-07): `deposit-worker --loop` (quick pass every 20 s for approved and new jobs, full pass every 10 min) and `plan-change-worker --loop` (every 20 s) run as systemd services from deploy/famly-{deposit,plan-change}-worker.service.example; each pass gets a fresh Worker and a file lock. Install: copy the units, `systemctl enable --now`, delete the deposit-worker crontab line.
- Prod .env (2026-11-18): COMMIT_ENABLED true, allow-list `*`, QUEUE_MODE auto, ONBOARD_MODE live, BILL_PAYER on, LEGACY_WRITE off. Queue 303 done, 0 held.

## .env switches (names only; values live in .env)
- COMMIT_ENABLED (master switch for Approve commits; dev false) and COMMIT_ALLOWED_CHILD_IDS (allow-list, `*` = all).
- QUEUE_MODE off | dry_run | auto (unset = dry_run), QUEUE_AUTO_COMMIT on | off (default off: every queued plan waits for Slack Approve; QUEUE_ALLOWED_INSTITUTIONS removed 2026-11-27).
- ONBOARD_MODE off | dry | live (default off; dev off), ONBOARD_ALLOWED_DEAL_IDS, ONBOARD_TEST_DEAL_IDS, ONBOARD_ENFORCE_ALLOWLIST (only `off` disables).
- ONBOARD_BILL_PAYER on | off (default off), ONBOARD_BILL_PAYER_DETAIL_SELECTION, ONBOARD_URN_GENERATION on | off (default off; ON in prod and working, confirmed 2026-11-26).
- ONBOARD_JOIN on | off (default off; registry stage 4), ONBOARD_JOIN_LEAVING_REASON_ID (optional, only if the probe shows Famly needs one). CHILDREN_REGISTRY_PATH must reach the web process and the onboard worker.
- BILL_PAYER_AUTO_INVOICING on | off (default off): automatic invoicing after the onboarding and ad hoc bill payer stage.
- ADHOC_REQUEST_NOTIFY on | off (default off): `adhoc-requests` posts new pending ad hoc requests from Famly to Slack (docs/pipelines/adhoc.md).
- ENROLMENT_FORM on | off (default off): email Famly's enrolment form to a new child's family after the contacts (onboarding and ad hoc, not child_creation).
- PLAN_FLAG_LEGACY_WRITE (default on; `off` stops writing famly_plan_uploaded), ONBOARD_SCOPE_LEAVE_AFTER (default 2026-01-01).
- FAMLY_SYNC_BILL_PAYER on | off (default off; the contact sync moves the HubSpot Bill Payer label only when on and FAMLY_SYNC_MODE=live).
- XERO_AUTO_SYNC on | off (default off): `xero-sync-run --confirm` (cron) runs the Xero contacts + invoice syncs from Famly webhooks; needs XERO_SYNC_MODE=live too.
- XERO_CONTACT_ARCHIVE on | off (default off): the nightly `xero-sync-run --all` archives the Xero contacts of inactive families with nothing owed.
- XERO_SLACK_USER (Slack user id, unset = channel): the Xero sync's Slack messages and invoice decisions go to that person's DM.
- HUBSPOT_OWNER_SLACK `hubspotOwnerId=SlackUserId,...` (unset = no cc): the deal owner is cc'd on per-deal Slack messages (onboarding, ad hoc, deposits, plan change, plan preview/status).
- ADVANCED_FEE_INVOICE_SLACK (Slack user id, unset = no tag; set in prod 2026-12-16): tagged on the request to create an advanced fee invoice.
- FAMLY_WEBHOOK_SECRETS `site=secret,...` (one Famly webhook per nursery; unknown site = 404).
- REFERENCE_DIR (outside the repo, shared by web, workers and cron), PREVIEW_STORE_PATH, ONBOARD_STORE_PATH.
- Secrets (never print): XERO_<SITE>_CLIENT_SECRET, FAMLY_ACCESS_TOKEN, HUBSPOT_TOKEN, SLACK_BOT_TOKEN, SLACK_SIGNING_SECRET, INTAKE_SHARED_SECRET.

## Open work and parked
- HubSpot workflow: add the deal record id to the plan_preview webhook body and remove the step that sets famly_plan_uploaded (no flag is written until the id is sent).
- Audit: check that each funded and advanced-fee plan's own start date is accurate (not checked yet).
- Parked: adding a HUBSPOT reference to an EXISTING child (needs a full children.update echo; not built); adding a reference to an existing contact (full contacts update; not built); parent app roles and logins; Shoreditch URN site code.
- Delete when done: temporary `urn_lookup` and `delete_plans` actions; probe commands (`probe-bill-payers`, `probe-child-create`, `probe-contact-create`) once no longer needed.

## Commands used most
- `python main.py onboard-enqueue --deal-id ID [--reopen-done]` queue a deal (`--file PATH --limit N|--all` for a batch).
- `python main.py onboard-dry-run --deal-id ID` plan only, no writes.
- `python main.py onboard-worker [--once]` run the onboarding worker.
- `python main.py onboard-audit --operations [--out CSV]` read-only audit of onboarded deals.
- `python main.py onboard-quality-check [--baseline|--digest]` the cron job.
- `python main.py queue-worker [--once]`, `queue-status`, `queue-list`, `queue-held`, `queue-pause`, `queue-resume`, `queue-cancel`.
- `python main.py plan-check --file ids.txt` read-only check of deals against the plan rules.
- `python main.py reference-refresh [--dry-run]` and `pull-references` refresh reference/ JSON.
- `python main.py hubspot-set-plan-status --from-famly (--operations|--file) [--confirm]` backfill plan status (dry run by default).
- `python main.py chain-status|chain-resume|chain-cancel|chain-sweep` manage create_timeline chains.

## To confirm
- Prod ONBOARD_ENFORCE_ALLOWLIST (screenshot cut off at `of…`, likely off = allow-list not enforced). 34 held jobs in var/onboard_jobs.sqlite3 (last 10 Nov).
- Whether the 2026-10-28/29 work (plan status, rejection sub-codes, held-queue visibility, reference-refresh and its cron, pricing-input guards) has been deployed and exercised live; those entries say "fakes only, NOT run live".
- Whether the quality-check cron runs at 07:30 London or UTC on the droplet (cron may ignore CRON_TZ; switch to 06:30 on 2027-03-28 if UTC).
- Open in the archive: month-end group boundary rule, `var/urns_missing.txt`, sibling deals sharing one Bill Payer label.
