# HubSpot checks and one-off HubSpot writers (funding start, phones)

Read this before changing this pipeline. Rules moved word for word from CLAUDE.md (2026-12-04); CLAUDE.md keeps the general rules and the list of writers.

## Rules
- HubSpot funding start (Drew, 2026-12-02, replaces 2026-12-01): funding may start before the child's `actual_start_date_1`; the start date overrides it (checks use the later of the two). `hubspot-nightly-check` is read-only. The only `funding_start_date` writer is the one-off `hubspot-funding-start-revert --confirm`, which puts back the values the 2026-12-02 nightly run moved (`HubSpotDealWriter.write_funding_start`, one PATCH per deal, never retried). Neither writes Famly.
- HubSpot phones (Drew 2026-12-03): `phone` is the mobile, `work_number` (phone-number property) the work phone, both ways: onboarding and ad hoc creates send the first of `phone` (MOBILE), `mobilephone` (MOBILE), `work_number` (WORK), WhatsApp. The one `work_contact_number` writer is the one-off `hubspot-work-number-migrate --confirm`: copies `work_contact_number` into an EMPTY `work_number` only when it normalises to +44 E.164 (others listed `skipped_unnormalised`, never sent; batches of 100, `write_work_numbers`, never retried; a different `work_number` is listed, never overwritten; CSV ids only). Drew deletes `work_contact_number` by hand afterwards.
- HubSpot email restore (Drew 2026-12-11): HubSpot's own Xero app (contact sync now off) blanked contact `email` on 2026-12-10, copying our email-less Xero contacts. One-off `hubspot-email-restore [--confirm]` (dry unless --confirm): contacts with no email modified since 2026-12-10; restores the last non-blank value from property history only when the newest change is a blank by an INTEGRATION (Xero or unlabelled) on/after 2026-12-10; a set email is never touched; one PATCH of `email` per contact (`write_restored_email`), never retried; 409 = `conflict`. CSV ids + outcome + blanking source only, never emails.

## Status
- HubSpot nightly check (cron 03:00 London; read-only again on branch funding-start-revert): only funded deals (entitlement + funding start); checks use the effective funding start (later of funding start and child's start); lists funding/start changed since the plan, funding ending before it starts, starting after leaving. The 2026-12-02 run moved 30 funding starts; `hubspot-funding-start-revert` (dry unless --confirm) puts them back.
- `onboard-audit` fees: compared on the GET estimate of the plan in force today (what Famly's screen shows; branch audit-fee-source). `--preview-estimate` (only PUT, preview-only) is information only: it came out £136-152 high on funded plans (2026-11-30). Plan dates compare the span of all plans (funding/advanced fees split plans): plan_from_differs / plan_to_differs / plan_gap_between_plans.

## Design docs
docs/plans/hubspot-nightly-check.md
