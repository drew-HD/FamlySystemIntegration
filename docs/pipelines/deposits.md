# Deposits (`actions/deposit`)

Read this before changing this pipeline. Rules moved word for word from CLAUDE.md (2026-12-04); CLAUDE.md keeps the general rules and the list of writers.

## Rules
- Famly writer: the deposit pipeline (`actions/deposit`: deposit ADDS and invoices only, never edits or deletes; DEPOSIT_MODE live (no deal allow-list), Slack approval for the first deposit, later installments on schedule; every invoice previewed and held unless its total is exactly the deposit; `deposit-backfill --confirm` adds paid deposits)

## Status
- Worker service (branch worker-services): `deposit-worker --loop` replaces the 10-minute cron (quick pass every 20 s: approved jobs and waiting jobs not seen yet; full pass every `--sweep` 600 s; lock var/deposit_worker.lock). deploy/famly-deposit-worker.service.example.
- Deposits (`actions/deposit`; probe merged a4ab68d, worker on branch deposit-worker, fakes only): webhook `deposit_enqueue` -> job waits for child, bill payer and plan_created -> Slack Approve -> first deposit + invoice (period = the following Sunday only, due in 7 days; preview must equal the deposit, then Persist, notify on). Deal property `famly_deposit_status`: deposit_added / needs_attention (live only; no deal allow-list). Famly's own invoice run is at midnight on the 1st (Drew). 50/25/25: later deposits added the day before their date (1st of month), own invoice on that date from 08:00 London unless the regular run bills the child that month. Cron `deposit-worker` every 10 min. `deposit-backfill` (dry unless --confirm): paid stages get one PAID_EXTERN deposit, Deposit Pending is queued, 50/25/25 listed for a hand check. Probe facts (live 2026-11-27): a POST adds, decimals kept, paid reads back PAYED_EXTERNALLY, unpaid PENDING; preview leaves paid deposits out.
- Deposit Retry + preference default (branch deposit-retry-main, fakes only): hold notices before approval carry a Retry button (held -> waiting, nonce, once; restarts the wait); not for deposit_exists / not_live or after approval. Empty Deposit Preference = Full Deposit Payment (approval says so; HubSpot not written).
