# Plan: HubSpot fees as they are NOW (branch hubspot-current-fees, plan only)

## What produces the figures (HubSpot reads 2026-12-01: property definitions + property history on deals 54207874107, 30157940807, 54249750026)
- `billable_fees` (Billable Fees), `weighted_revenue` (Discounted Billable Fees), `balancing_of_fees_due` (Undiscounted Fees), `combined_income`, `revenue`, `chargeable_hours_per_month`, `total_hours_per_month`, `custom_child_age_calculation__yrs_`: HubSpot calculated properties (history source "HubSpot Calculation"). The connector does not return the formulas; they follow their inputs.
- Inputs, all set by workflows (history source = workflow name, portal 5857532):
  - `chargeable_days_fee`, `gross_nursery_fees`, `educational_materials__activities_fee`: "Ops & Sales - Non-Funded Income Properties" (flow 1846050580) and "Ops & Sales - Funded Income Properties" (flow 1851636502); the funded one overwrites as soon as a funding type/hours is on the deal.
  - `funding_amount`: "Ops & Sales - Estimated Funding Income" (flow 1852803123). `funded_hours_per_month`: "Funded Hours per Month Set" (flow 1851377205) or staff by hand.
  - `fee_group` (Under 3 / Over 3): "Fee Group Allocation" (flow 1640034182) sets Over 3; "Active in School Age Calculation Check" (flow 1755438848) sets it back to Under 3. On deal 30157940807 they flip it about weekly since Sep 2026, re-triggering the fee workflows each time.
  - `type_of_early_years_funding`: staff, or "Ops - 3 year old funding eligibility" (flow 1846191715).
  - `today_s_date`, `next_billing_month_start` and the other invoice-month dates: "Set Invoice Month Properties" (flow 1765955223), daily.
- Why fees run ahead (two causes): (1) Fee Group Allocation moves a child to Over 3 ahead of the birthday (likely on age at the next billing month or a look-ahead; formula not readable here); (2) funding type/hours are entered when the council confirms, before `funding_start_date`, and the Funded Income workflow does not wait for that date (deal 54249750026: billable_fees dropped from funded figures entered by staff on one day).

## Proposal: two sets of properties
- Keep the existing names as CURRENT (what Famly bills this month); add a parallel NEXT set for the invoice month, so reports keep working.
- New properties (number, then calculated): `next_fee_group`, `next_chargeable_days_fee`, `next_funding_amount`, `next_billable_fees`, `next_discounted_billable_fees`, plus `next_fee_effective_date` (date the next figure starts).

## What Drew changes in HubSpot (property by property, workflow by workflow)
1. Clone "Fee Group Allocation" (1640034182) to set `next_fee_group` (keep its look-ahead); change the original to use age on `today_s_date` (3rd birthday on or before today = Over 3). Check "Active in School Age Calculation Check" (1755438848) uses the same rule so the weekly flip stops.
2. Clone "Ops & Sales - Funded Income Properties" (1851636502) to write the `next_*` set; in the original add a branch: if `funding_start_date` is after `today_s_date` (or empty), use the Non-Funded path.
3. Same for "Ops & Sales - Estimated Funding Income" (1852803123): `funding_amount` = 0 until `funding_start_date`, clone writes `next_funding_amount`. Also check `funding_end_date` (funding stopped = 0).
4. "Ops & Sales - Non-Funded Income Properties" (1846050580): read `fee_group` (current) only; clone reads `next_fee_group`.
5. Calculated properties: copy the formulas of `billable_fees` and `weighted_revenue` into `next_billable_fees` / `next_discounted_billable_fees` using the `next_*` inputs. Leave `balancing_of_fees_due`, `combined_income`, `revenue` on current unless invoices need them.
6. Re-enrol: all four fee workflows need a daily trigger (e.g. on `today_s_date` change from flow 1765955223) so current flips on the birthday / funding start day.
7. Any invoice workflow, report or export that relies on the ahead figure: switch it to the `next_*` properties (Drew to list; not readable from here).

## Repo readers
- `actions/onboard_audit/runner.py:679` `billable_fees` (plan_fees_differ, fee_bucket): wants CURRENT (compares Famly's plan in force today). After the change, the 2-month-ahead flags go away; no code change.
- `actions/onboard_audit/runner.py:72,742,744` `weighted_revenue`, `funding_amount` (detail CSV): CURRENT. Optional: add `next_billable_fees` as a detail column (information only).
- `actions/plan_check/runner.py:80` `billable_fees` (present and numeric only): either; no change.
- `core/hubspot.py:64` reads `billable_fees` for the above. Plan creation does NOT read HubSpot fees (Famly prices from its own catalogue; funding comes from the workflow's plan_preview body, not in this repo).

## Open questions
- Formulas of the calculated properties and the exact look-ahead in Fee Group Allocation (connector cannot read workflows); do invoices still use these figures now Famly bills?
- Fee group change: Famly switch on the birthday or the 1st of the next month? Decides the CURRENT rule in step 1.
