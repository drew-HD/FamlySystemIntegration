# Famly -> Xero sync (`actions/xero_probe`, later `actions/xero_sync`)

Read this before changing this pipeline. Plan approved 2026-12-09 (Drew); steps: 1 probes, 2 contacts, 3 invoices, 4 invoice changes, 5 payments (separate design).

## Rules (Drew 2026-12-09)
- Site -> Xero organisation by exact name (`core/xero.py` SITE_ORGS): HDCITY -> HD City Ltd, HDWEST -> HD Westminster Ltd, HDCW (Canada Water) -> HD Southwark Ltd. Missing or duplicate name = error, never a guess.
- Only Famly invoices are synced (from a cut-over date), plus every Famly bill payer as a Xero contact (keyed by the Famly billPayerId in ContactNumber; an email match to an existing Xero contact is a Slack-confirmed hold, never auto-linked).
- One Xero line per bucket: ad hoc -> 1010, deposit -> 7000, nursery fees -> 1000 when the billed month is the invoice's month, 7100 (fees invoiced in advance) when it is a later month. A line spanning months or of an unknown type = held + Slack flag, never guessed.
- `core/xero.py` is GET-only until step 2/3 adds a narrow writer. Tokens: var/xero_tokens.json (0600), refresh token single use, refreshed under a file lock and written atomically. Never log tokens or response bodies.

## Status
- Step 1 (branch xero-probe, fakes only): `xero-auth` (one-time consent), read-only `xero-probe` (organisations + accounts 1000/1010/7000/7100 per site) and `famly-invoice-probe --site S [--limit N] [--since D]` (line types incl. which is the deposit, keys, months, multi-child invoices; raw to reports/xero_probe/). Next: Drew creates the Xero app and sets XERO_* in prod .env, then runs xero-auth, xero-probe and famly-invoice-probe per site (each approved).
