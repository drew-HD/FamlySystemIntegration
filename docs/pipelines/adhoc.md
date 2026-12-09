# Ad hoc pipeline (`actions/adhoc`) and the ad hoc invoice

Read this before changing this pipeline. Rules moved word for word from CLAUDE.md (2026-12-04); CLAUDE.md keeps the general rules and the list of writers.

## Rules
- Famly writer: the ad hoc invoice (`actions/adhoc/invoice.py`, Drew 2026-12-02: after a VERIFIED ad hoc booking, ONE invoice per job for the child's one bill payer, period the Sunday after the last booked session (from = to), previewed first and sent only if the total is exactly the approved total, never resent; then the ad hoc deal moves Approved -> Invoice Sent, one HubSpot PATCH; ADHOC_INVOICE=on with ADHOC_MODE live, covered by the plan approval; `adhoc-invoice-send --deal-id --confirm` sends the same invoice by hand for a done job that has none. A new ad hoc child, and every onboarding job, with no contact labelled Bill Payer gets one picked (`links.assume_bill_payer`): lowest-id contact with email and full name, else lowest id, Drew 2026-12-02)
- Enrolment form: a new ad hoc child with a contact gets Famly's enrolment form behind ENROLMENT_FORM=on, once, no gate (problem `enrolment_form_unconfirmed`, never a stop). Rules in docs/pipelines/onboarding.md.

## Status
- Ad hoc (on main unless noted): read-only `adhoc-audit`, `adhoc-dry-run`, `adhoc-probe-read`; test-children-only `create-test-children` / `adhoc-probe-write`; worker steps 1-2 (jobs table, dry mode, Slack gate; ADHOC_MODE default off, prod dry). Step 3a (live writes for an EXISTING child: book, tag, end date) on branch adhoc-writes, fakes only, NOT run live; new-child creation (3b) and the intake webhook are not built. Design: docs/adhoc_design.md.
- Ad hoc invoice (branch adhoc-invoice, fakes only): after a verified booking the worker previews the bill payer's invoice for the following Sunday and sends it only if the total equals the approved to-pay amount, then moves the deal to Invoice Sent. ADHOC_INVOICE=on (default off). Probe first: `adhoc-probe-write --confirm --step invoice-preview`.
- Ad hoc worker service (`famly-adhoc-worker`, installed and active): `run_forever` is a robust loop (drain, idle sleep 10 s, errors by type, clean SIGTERM); template `deploy/famly-adhoc-worker.service.example`, NOT installed; restart the unit after editing `.env`.
- Ad hoc + registry (branch adhoc-registry, stages 2-3): registry match before create, operations child booked without tag, registry rows, Slack and HubSpot note/`famly_followup` reports. Fakes only. Needs the HubSpot property `famly_followup` (dropdown) before live.
- Child-match question (branch adhoc-sibling, fakes only, Drew 2026-12-09): asked whenever the email/registry match hold has one candidate, even with other holds (listed under it); buttons That's the child / Sibling: create a new child / Create a new child / Reject. Sibling plans as a new child, then records the registry sibling link and posts a 👪 notice with both names. An answer re-plans; a hold still there posts Retry, and Retry copies a Sibling or Create a new child answer to the fresh job (in the same INSERT); "That's the child" is not copied (it would override a match the deal gains), so it is asked again.

## Design docs
docs/adhoc_design.md, docs/adhoc_3b_design.md
