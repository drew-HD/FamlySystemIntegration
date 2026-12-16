# Children registry (var/children_registry.sqlite3)

Read this before changing this pipeline. Rules moved word for word from CLAUDE.md (2026-12-04); CLAUDE.md keeps the general rules and the list of writers.

## Rules
- Storage rules: see the storage exception in CLAUDE.md. The join writes are in docs/pipelines/onboarding.md.

- Children not held (Drew 2026-12-16): `registry-remove --child-id ID... [--reason requested|test_child|deleted_in_famly] [--confirm]` deletes a child's registry rows and keeps the id out for good (`excluded_children`: id and code only; every add skips it). Lists only without --confirm; no copy is kept, and the child's lines go from the nightly reports/ CSVs; `--allow-again` undoes the exclusion. Never touches Famly or HubSpot.
- Test children: `registry-refresh` reads Famly's test flag each night and deletes those children's registry rows (not an exclusion: without the flag they come back). A failed read, or more than 20 flagged children, stops the refresh before any write. Excluded and test children, and their deals, raise no issue; a deal that points at one of them AND at a held child is reported and not linked.
- An excluded child who is still in Famly: ad hoc bookings never add the Ad Hoc Only tag or remove the end date (we cannot see an operations deal), `adhoc-leave-dates` lists them as not in the registry when they have ad hoc sessions and no plan, and the similar-name question cannot find them (no name is kept).
- Dashboard (Drew 2026-12-16): `registry-send [--confirm]`, REGISTRY_SEND_MODE=off|live, REGISTRY_SEND_URL (https), REGISTRY_SEND_SECRET (32+ characters, the same on the dashboard). Ids and codes only: Famly child id, nursery, deal ids and types. The whole list each night; refused when empty or when the last refresh is over 36 hours old; children gone from Famly are left out. Receiver contract: docs/plans/registry-dashboard-receiver.md. Cron, after the 02:30 refresh: `0 4 * * * cd /home/drew/famly && flock -n /tmp/registry_send.lock /home/drew/famly/venv/bin/python main.py registry-send --confirm >> logs/registry_send.log 2>&1`

## Status
- Removals, test children and dashboard send: LIVE 2026-12-16 (removals, refresh and first send run by hand; cron 04:00 London, first automatic send 2026-12-17).
- Children registry (branch children-registry, stage 1): var/children_registry.sqlite3 (CHILDREN_REGISTRY_PATH), `registry-backfill` (read-only, dry run unless --confirm), `registry-lookup`, `registry-stats`. Fakes only, not run live. Design: docs/registry_design.md.
- Registry nightly refresh (branch registry-refresh, fakes only): `registry-refresh [--dry-run]`, cron 02:30 London (line in docs/registry_design.md); nightly Slack list of every open issue (child name, deal link, how to fix, new ones marked; closed deals left out), branch registry-refresh-issues.

## Design docs
docs/registry_design.md
