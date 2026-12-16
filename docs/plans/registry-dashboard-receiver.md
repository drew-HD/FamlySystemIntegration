# Brief for the KPIdashboard repo: receive the nightly children registry

Goal: each night the Famly server sends every child's Famly id with its HubSpot deal ids. Store it so the dashboard can join Famly figures to HubSpot deals. The sender is `actions/registry/send.py` in the famly repo.

**Request**: `POST` over HTTPS to a new path (for example `/hooks/famly-registry`), about 04:00 London, up to 3 tries.
```
X-Registry-Timestamp: 1797393600
X-Registry-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<raw body>" with the shared secret>

{"version": 1, "generatedAt": "...", "refreshedAt": "...", "count": 370,
 "children": [{"famlyChildId": "uuid", "site": "HDCW", "deals": [{"dealId": "123", "kind": "adhoc"}]}]}
```
`site` is HDCITY, HDCW, HDWEST or null. `kind` is operations, adhoc or weekend_school. `deals` can be empty. Keep ids as text. A deal belongs to one child; a child can have several deals.

**Checks, in order, before anything is stored**
1. Cap the body at 5 MB. Read the RAW body; check the signature with `hmac.compare_digest` before parsing. 401 if wrong.
2. 401 if the timestamp is more than 5 minutes away from now.
3. 422 if `version` is not 1, `count` differs from the number of children, the list is empty, a child id or deal id repeats, or a `kind` is unknown.
4. 409 if `generatedAt` is older than the stored one, or if the list has under 80% of the children now stored (an override for a person to use).

**Store**: two tables (children; child deals) replaced in ONE transaction, plus `generatedAt` and `refreshedAt`. A failure keeps the old list. Show or alert when `refreshedAt` is over 48 hours old.

**Answer**: 200 with `{"children": <number stored>}`. The sender treats anything else as a failure and posts to Slack.

**Rules**: the secret comes from the environment (the same value as REGISTRY_SEND_SECRET on the Famly server), never in git or logs. The path must not need a dashboard login, and nothing else may become public. No names are sent; do not add them.

**Tests**: good request; wrong signature; old timestamp; repeat of the same request; count mismatch; much smaller list; a database error keeps the old list.
