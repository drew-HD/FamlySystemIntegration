# Children registry (var/children_registry.sqlite3)

Read this before changing this pipeline. Rules moved word for word from CLAUDE.md (2026-12-04); CLAUDE.md keeps the general rules and the list of writers.

## Rules
- Storage rules: see the storage exception in CLAUDE.md. The join writes are in docs/pipelines/onboarding.md.

## Status
- Children registry (branch children-registry, stage 1): var/children_registry.sqlite3 (CHILDREN_REGISTRY_PATH), `registry-backfill` (read-only, dry run unless --confirm), `registry-lookup`, `registry-stats`. Fakes only, not run live. Design: docs/registry_design.md.
- Registry nightly refresh (branch registry-refresh, fakes only): `registry-refresh [--dry-run]`, cron 02:30 London (line in docs/registry_design.md); nightly Slack list of every open issue (child name, deal link, how to fix, new ones marked; closed deals left out), branch registry-refresh-issues.

## Design docs
docs/registry_design.md
