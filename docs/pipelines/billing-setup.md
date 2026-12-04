# Automatic invoicing (`actions/billing_setup`)

Read this before changing this pipeline. Rules moved word for word from CLAUDE.md (2026-12-04); CLAUDE.md keeps the general rules and the list of writers.

## Rules
- Famly writer: the automatic invoicing update (`actions/billing_setup`: only `updateBillPayerSetups` with MONTHLY and send automatically, on the internal API; `billing-setup-backfill --confirm` for every payer, and after each successful bill payer stage in the onboarding and ad hoc workers behind BILL_PAYER_AUTO_INVOICING=on; sent once per batch, never retried)

## Status
- Automatic invoicing (branch auto-invoicing, fakes only): `billing-setup-backfill [--ids|--sites] [--confirm]` sets every bill payer to MONTHLY + send invoices automatically (`updateBillPayerSetups`, internal API, batches of 25, never retried, CSV in reports/); workers do the same after a successful bill payer stage when BILL_PAYER_AUTO_INVOICING=on (flag `bill_payer_autoinvoice_unconfirmed`, never a stop).
