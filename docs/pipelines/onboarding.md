# Onboarding pipeline (`actions/onboard`), registry join, child_creation, bill payer, Parent role

Read this before changing this pipeline. Rules moved word for word from CLAUDE.md (2026-12-04); CLAUDE.md keeps the general rules and the list of writers.

## Rules
- The only other Famly writers are the onboarding worker (`actions/onboard`: child and contact CREATES, plus the registry stage 4 JOIN of an ad hoc child: its active dates (start only ever moved earlier, end date with reason "Other") and removal of the Ad Hoc Only tag, never the group or sessions, behind ONBOARD_JOIN; live mode, allowlisted deals, Slack Gate A; jobs from the `child_creation` action (any pipeline or stage: child, contacts and bill payer only, never a join; first day = start date else the first ad hoc session) skip the allow-list but not Gate A. One bill payer per child: of several Bill Payer-labelled contacts one is chosen (one already a Famly payer, else the oldest with an email and full name), and every parent contact is linked as an invoice recipient, one call each, never retried, in the onboarding and ad hoc workers)
- Contacts the onboarding and ad hoc workers CREATE get Famly's Parent role on the child (login + invite) behind CONTACT_PARENT_ROLE=on (Drew 2026-12-02; `inputs.contact_roles`); contacts already in Famly and parents created earlier are never given or changed a role.
- Onboarding rules: an end date is always sent (deal value or the 4th-birthday default, written back only when empty); HubSpot never blocks Famly (missing properties are warned about and skipped); summary comparisons are flags, never stops; contacts are tried independently, bill payer first.

## Status
- Onboarding pipeline (`actions/onboard`): HubSpot deal -> queue -> Slack Gate A approval -> Famly child, contacts and bill payer CREATES (never updates or deletes), then write-back to HubSpot. Webhook `POST /intake` action `onboard_enqueue`. End date always sent; HubSpot never blocks Famly; Retry button on hold notices.
- Gate A rewrite (branch onboard-gate-message, fakes only): names, emails, real dates, Actions/Summary/Warnings; a bill payer email match asks Same / Siblings (registry `sibling_links`) / Different (a NEW payer with the same email). Different is NOT probed live: Famly may refuse a duplicate email, and later deals with that email will flag bill_payer_ambiguous.
- child_creation (branch child-creation, fakes only): webhook action `child_creation` / `child-creation-enqueue --deal-id` queues an onboarding job (source child_creation) for any pipeline or stage: child, contacts, bill payer only; no allow-list; registry match = same-child question ("same" = hold, nothing created). One bill payer per child (several labelled: existing Famly payer wins, else oldest complete contact) and every parent contact an invoice recipient (onboarding and ad hoc).
- Registry stage 4 (branch registry-stage4, fakes only, NOT run live): a nursery deal joins an ad hoc child (registry match before create, same-child Slack question, dates/tag join writes, registry rows). ONBOARD_JOIN default off; probe steps `join-dates` / `untag` first. See docs/registry_design.md.

## Design docs
docs/famly_onboarding_pipeline_design.md, docs/onboarding_bill_payer_design.md, docs/onboarding_pipeline_state_and_checks.md, docs/registry_design.md
