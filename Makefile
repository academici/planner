SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

UV      ?= uv
PY      := $(UV) run --frozen python
PYTEST  := $(UV) run --frozen pytest
RUFF    := $(UV) run --frozen ruff
PYRIGHT := $(UV) run --frozen pyright
COMPOSE := docker compose -f deploy/compose.dev.yaml -p planner-dev

WEB_TEST_WORKERS ?= 2

export PLANNER_DATABASE_URL      ?= postgresql://planner:planner_dev@127.0.0.1:54329/planner_dev
export PLANNER_TEST_DATABASE_URL ?= postgresql://planner:planner_dev@127.0.0.1:54329/planner_test

.PHONY: help sync fmt fmt-check lint typecheck arch docs-check check-touched test test-pg gen gen-check sql-check schema-check check web-check web-dev web-build e2e-web db-up db-down db-reset db-psql

help:  ## list currently defined targets
	@awk -F':.*## ' '/^[a-z0-9-]+:.*## / {printf "  %-14s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

sync:  ## install the locked environment
	$(UV) sync --frozen

fmt:  ## format and autofix
	$(RUFF) format src tests tools scripts
	$(RUFF) check --fix src tests tools scripts

fmt-check:  ## formatting is clean
	$(RUFF) format --check src tests tools scripts

lint:  ## ruff without fixes
	$(RUFF) check src tests tools scripts

typecheck:  ## strict source, basic tests, tools, and scripts
	$(PYRIGHT)

arch:  ## enforce AST architectural boundaries and file hygiene
	$(PYTEST) -q tests/architecture

docs-check:  ## verify relative Markdown links and heading anchors
	$(PY) tools/check_links.py

check-touched:  ## run diff-aware local preflight for touched areas
	$(PY) tools/check_touched.py

gen:  ## generate OpenAPI 3.1 and contract artifacts
	$(PY) tools/gen.py

gen-check:  ## verify generated artifacts have zero drift
	$(PY) tools/gen.py --check

sql-check:  ## validate packaged SQL migrations offline
	$(PY) tools/check_sql.py

schema-check: sql-check  ## validate SQL, schemas, OpenAPI 3.1, error catalog, and codegen freshness
	$(PY) tools/schema_check.py

test:  ## run unit and integration tests
	$(PYTEST) -q

test-pg:  ## verify PostgreSQL 16 migrations/schema drift and run PG tests with PLANNER_REQUIRE_PG=1
	@test -n "$${PLANNER_TEST_DATABASE_URL:-}" && test -n "$${PLANNER_TEST_DATABASE_URL//[[:space:]]/}" || { echo "ERROR: PLANNER_TEST_DATABASE_URL must be non-empty" >&2; exit 1; }
	@test "$${PLANNER_TEST_DATABASE_URL}" != "$${PLANNER_DATABASE_URL:-}" || { echo "ERROR: PLANNER_TEST_DATABASE_URL must not equal PLANNER_DATABASE_URL" >&2; exit 1; }
	$(PY) tools/verify_pg_migrations.py
	PLANNER_REQUIRE_PG=1 $(PYTEST) -q -n 0 -m pg

check: fmt-check lint typecheck schema-check arch docs-check test  ## run formatting, lint, typecheck, schema-check, arch, docs-check, and tests

web-check:  ## install, check, and build the web app and verify bundle budgets
	cd web && npm ci --no-audit --no-fund && VITEST_MAX_FORKS=$(WEB_TEST_WORKERS) npm run check && npm run build && npm run budget

web-dev:  ## run the web development server
	cd web && npm run dev

web-build:  ## install locked dependencies and build web/dist
	cd web && npm ci --no-audit --no-fund && npm run build

e2e-web:  ## run Playwright web E2E tests
	cd web && npx playwright test

db-up:  ## start dev PostgreSQL and wait for its healthcheck
	$(COMPOSE) up -d --wait

db-down:  ## stop dev PostgreSQL, keeping its named volume
	$(COMPOSE) down

db-reset:  ## recreate only planner_dev and planner_test, including pgcrypto
	$(COMPOSE) exec -T postgres psql -X -U planner -d postgres -v ON_ERROR_STOP=1 \
	  -c "DROP DATABASE IF EXISTS planner_dev WITH (FORCE)" \
	  -c "DROP DATABASE IF EXISTS planner_test WITH (FORCE)" \
	  -f /docker-entrypoint-initdb.d/01-databases.sql

db-psql:  ## psql into the compose's planner_dev database
	$(COMPOSE) exec postgres psql -X -U planner -d planner_dev
