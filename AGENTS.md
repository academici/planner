# AGENTS.md — Working Guidelines for `academici/planner`

This file defines mandatory operating rules, architectural invariants, and verification gates for agents and contributors working in this repository.

## 1. Repository Scope and Hard Invariants

- **Stay inside this repository**: sibling checkouts (`../ai-core`, `../orch`, `../skills`, `../swissknifeman`) are read-only dependencies; never edit them from a `planner` task.
- **Immutable baseline migration**: NEVER modify `src/planner/adapters/postgres/migrations/sql/0001_planner_baseline.sql`. Its packaged checksum (`0.1.0:d91477c81683`) is enforced by `tools/check_sql.py` and `tools/verify_pg_migrations.py`. Additive schema changes require a new numbered migration file.
- **Packaging invariants**: preserve `web/tests/c03-review-regressions.test.ts`:
  - `web/src/api/types.ts` must never contain empty `export interface Foo {}` declarations.
  - `pyproject.toml` must keep `only-include = ["src/planner", "deploy/compose.local.yaml", "web/dist"]` and `[tool.hatch.build.targets.wheel.sources]` mappings (`"deploy" = "planner/_deploy"`, `"web/dist" = "planner/_web"`).
  - `deploy/compose.yaml` and `deploy/compose.hub.yaml` must keep `planner --yes config set` flag ordering.
- **CI policy**: never add `.github/dependabot.yml` or `schedule:` / cron triggers to `.github/workflows/`. All third-party GitHub Actions and container images must be pinned to immutable commit SHAs or digests.

## 2. Detailed Guidelines

Read the focused guides in `.agents/guidelines/` before making non-trivial changes:

- [Guidelines Index](.agents/guidelines/README.md)
- [Architecture & Module Boundaries](.agents/guidelines/architecture.md)
- [Security & Reliability](.agents/guidelines/security.md)
- [Testing, Preflight & CI](.agents/guidelines/testing-and-ci.md)
- [Web Frontend Standards](.agents/guidelines/frontend.md)

Architecture and operational references:

- [Architecture Overview](docs/architecture/overview.md)
- [Codebase Map](docs/architecture/CODEBASE-MAP.md)
- [Server Mode & PostgreSQL Guide](docs/guides/server-mode.md)
- [Continuous Integration Guide](docs/guides/continuous-integration.md)

## 3. Mandatory Verification Before Finishing

Run the local preflight matching your changes, and run the full check before concluding:

```bash
# Fast diff-aware preflight
make check-touched

# Full Python, schema, architecture, and docs verification
make fmt-check lint typecheck schema-check arch docs-check
uv run --frozen pytest -q

# Web verification (when web/ or OpenAPI/schemas changed)
cd web && VITEST_MAX_FORKS=2 npm run check && npm run build && npm run budget

# PostgreSQL 16 verification (when migrations or Postgres adapters changed)
make test-pg
```

When `.github/` workflows are modified, also validate with `actionlint` and `zizmor --persona regular .github`.
