# Continuous Integration Guide

GitHub Actions CI is defined in `.github/workflows/ci.yml` with a shared composite action in `.github/actions/setup-python/action.yml`.

## Trigger & Maintenance Policy

- **Triggers**: `pull_request` (targeting `main`), `push` (all branches), and manual `workflow_dispatch`.
- **No Dependabot**: `.github/dependabot.yml` is intentionally absent. Dependency updates are performed intentionally and verified against the full matrix.
- **No nightly/scheduled builds**: `schedule:` / cron triggers are intentionally omitted so CI runs only on real code changes or manual dispatch.

## Supply-Chain Hardening

- Top-level `permissions: { contents: read }` with zero write tokens.
- Every `actions/checkout` sets `persist-credentials: false`.
- Every third-party GitHub Action is pinned to a full 40-character commit SHA.
- Every container image (`postgres:16.4`, `rhysd/actionlint:1.7.12`) is pinned to a `@sha256:` digest.
- Every job defines an explicit `timeout-minutes` ceiling.
- Workflow changes are gated by both `actionlint` and `zizmor --persona regular .github` (configured via `.github/zizmor.yml`).

## CI Lanes

| Job | Checks |
| --- | --- |
| `lint` | `make fmt-check` and `make lint` (`ruff` across `src`, `tests`, `tools`, `scripts`) |
| `typecheck` | `make typecheck` (`pyright`) |
| `contracts-and-arch` | `make schema-check` (SQL, schemas, OpenAPI, codegen), `make arch` (AST boundaries), `make docs-check` (Markdown links) |
| `tests` | `uv run --frozen pytest -q` across Python `3.12` and `3.14` |
| `postgres` | PostgreSQL 16.4 service container -> isolated `planner_test` DB -> `tools/verify_pg_migrations.py` + `PLANNER_REQUIRE_PG=1 pytest -q -n 0 -m "pg and not e2e"` |
| `web` | Node 22 -> `make web-check` (`gen:types --check`, `tsc`, `eslint`, `vitest`, `vite build`, bundle budget) |
| `workflows` | `actionlint` + `zizmor --persona regular .github` |
| `gate` | Final aggregation job (`if: always()`) requiring every lane to report `success` |

## Sibling Workspaces in CI

Because `pyproject.toml` references local sibling paths (`../ai-core` and `../orch/crates/orch-py`), `.github/actions/setup-python/action.yml` checks out `academici/ai-core` and `academici/orch`, places them adjacent to `$GITHUB_WORKSPACE`, installs the pinned Rust toolchain (`1.99.1`) with `Swatinem/rust-cache`, and runs `uv sync --frozen`.
