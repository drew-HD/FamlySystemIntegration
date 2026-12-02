# Famly <-> HubSpot sync (planner design 2026-12-02, not approved yet)

Famly owns personal data; HubSpot owns plan data. Webhooks are hints: store ids only, a worker re-reads Famly and PATCHes only changed fields.

Part 1 (Famly -> HubSpot): `POST /famly/webhook` (auth per probe: signature or secret URL), ids queue var/famly_sync.sqlite3, worker `famly-sync` (FAMLY_SYNC_MODE off|dry|live). Child -> deal (names, DOB, URN), contact -> contact (name, email, phone, address); match via HUBSPOT reference then registry, never guess; one PATCH, never retried; logs = ids + field names. DOB change = Slack flag. Loop safety: equal values -> no PATCH; no HubSpot workflow re-triggers onboarding.
Part 2 (HubSpot -> Famly): new deal props funded_hours_per_week, funding_method; change props plan_change_date, change_monday..friday, change_funded_hours, change_funding_start_date, change_funding_method; plan_change_approval (Draft/Approved); server-owned famly_plan_change_status/note. Approved -> `/intake` `plan_change_enqueue` -> plan_update propose -> Slack approve -> runner.commit -> read-back. HubSpot workflow does the change-date overwrite; nightly check skips pending changes.

Build order: 1 merge plan-update-step1 + Famly webhook probe; 2 famly-sync-intake (dry); 3 famly-sync-child; 4 famly-sync-contact; 5 plan-change-read; 6 plan-change-approve; 7 plan-change-commit.
Probes: webhook auth/payload/retries and own-write echoes; contact lookup by reference; plan_update `to` trimming on test children; one HubSpot contact PATCH.
Open questions: blank Famly field clears or skips; Famly contact with no HubSpot match; child with ad hoc + nursery deals; bill payer label writes or flag only; exact change props; who resets the approval.

## Drew's answers (2026-12-02)
1. Blank Famly field: never clear HubSpot; list it for a future dashboard data-cleaning page (human approves).
2. Only contacts with parental responsibility in Famly (mother/father) go to HubSpot; grandparents, nannies etc. are skipped.
3. Child data goes to the nursery deal only, never ad hoc deals.
4. Bill payer change: move the HubSpot Bill Payer label to the new main payer; several payers in Famly = flag. HubSpot may later need more than one bill payer.
5. Plan-change property groups: change of hours (exists: date, monday..friday, approval, form submitted date); funding reconfirmation (new: reconfirm-by/grace period end, reconfirmed?, new end date, new grace period); advanced fee extension (partly exists: current period end, extend?, new period end, approval?).
6. No Draft value. Approved -> change goes to Famly at once; new property marks the Famly plan as having the change applied. On the change date a HubSpot workflow (Drew) copies approved change props into the main ones and clears them.
