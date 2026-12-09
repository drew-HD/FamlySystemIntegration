# Famly -> Xero sync (`actions/xero_probe`, later `actions/xero_sync`)

Read this before changing this pipeline. Plan approved 2026-12-09 (Drew); steps: 1 probes, 2 contacts, 3 invoices, 4 invoice changes, 5 payments (separate design).

## Rules (Drew 2026-12-09)
- Site -> Xero organisation by exact name (`core/xero.py` SITE_ORGS): HDCITY -> HD City Ltd, HDWEST -> HD Westminster Ltd, HDCW (Canada Water) -> HD Southwark Ltd. Missing or duplicate name = error, never a guess.
- Only Famly invoices are synced (from a cut-over date), plus every Famly bill payer as a Xero contact (keyed by the Famly billPayerId in ContactNumber; an email match to an existing Xero contact is a Slack-confirmed hold, never auto-linked).
- One Xero line per bucket: ad hoc -> 1010, deposit -> 7000, nursery fees -> 1000 when the billed month is the invoice's month, 7100 (fees invoiced in advance) when it is a later month. A line spanning months or of an unknown type = held + Slack flag, never guessed.
- Auth: one Xero Custom Connection per company, XERO_<SITE>_CLIENT_ID/_SECRET (dashboard server format), client-credentials token held in memory only. Each client must reach exactly its SITE_ORGS company by name, else error. `core/xero.py` is GET-only until step 2/3 adds a narrow writer. Never log tokens, secrets or response bodies.

## Status
- Step 1 (branch xero-probe, fakes only): read-only `xero-probe` (per site: right company, granted scopes, accounts 1000/1010/7000/7100) and `famly-invoice-probe --site S [--limit N] [--since D]` (line types incl. which is the deposit, keys, months, multi-child invoices; raw to reports/xero_probe/). XERO_<SITE>_* set in .env by Drew 2026-12-09. Next: merge, then run xero-probe and famly-invoice-probe per site in prod (each approved). Later steps need write scopes on the custom connections (xero-probe prints the granted ones).
