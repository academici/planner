# Testing, Preflight & CI Standards

## Local Verification Commands

- `make check-touched` — fast diff-aware preflight for modified areas.
- `make fmt-check && make lint` — Ruff formatting and lint across `src/`, `tests/`, `tools/`, `scripts/`.
- `make typecheck` — Pyright strict on `src/planner` and basic on `tests/`, `tools/`, `scripts/`.
- `make schema-check` — offline SQL checks (`tools/check_sql.py`), JSON Schema, OpenAPI 3.1, error catalog, and codegen drift (`tools/gen.py --check`).
- `make arch` — AST architectural boundary and file-hygiene suite (`tests/architecture/`).
- `make docs-check` — offline Markdown relative link and GitHub heading-anchor verifier (`tools/check_links.py`).
- `uv run --frozen pytest -q` — full Python test suite (must report `0 failed`).
- `make test-pg` — PostgreSQL 16 migration/schema drift check (`tools/verify_pg_migrations.py`) + `PLANNER_REQUIRE_PG=1 pytest -q -n 0 -m pg`.

## Isolated PostgreSQL Testing

`tools/verify_pg_migrations.py` refuses to run against production/default database names (`planner_projects`, `planner_host`, `postgres`, `template0`, `template1`). Always target an isolated test database (for example `planner_test`) with `timezone = 'UTC'` and `pgcrypto` installed, and ensure `PLANNER_TEST_DATABASE_URL != PLANNER_DATABASE_URL`.

## Test Quality Rules

- Do not use `@pytest.mark.xfail(strict=False)` to silence flaky or broken tests.
- Preserve documented monkeypatch seams tested in `tests/` (such as `execution.application.dispatch` and `worker` helpers).
- Add targeted security regression tests under `tests/security/` whenever hardening auth, fencing, HTTP, or MCP boundaries.

## CI Policy

- CI runs on `pull_request` (to `main`), `push` (all branches), and `workflow_dispatch`.
- **No Dependabot** (`.github/dependabot.yml` is forbidden) and **no nightly/scheduled builds** (`schedule:` triggers are forbidden).
- Pin every GitHub Action to a full 40-char commit SHA and every Docker image to a `@sha256:` digest, with `persist-credentials: false` and explicit `timeout-minutes`.
- Validate workflow changes locally with `actionlint` and `zizmor --persona regular .github`.
