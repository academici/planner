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

.PHONY: help sync fmt fmt-check lint typecheck test gen gen-check schema-check check web-check web-dev web-build db-up db-down db-reset db-psql

help:  ## list currently defined targets
	@awk -F':.*## ' '/^[a-z-]+:.*## / {printf "  %-14s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

sync:  ## install the locked environment
	$(UV) sync --frozen

fmt:  ## format and autofix
	$(RUFF) format src tests tools
	$(RUFF) check --fix src tests tools

fmt-check:  ## formatting is clean
	$(RUFF) format --check src tests tools

lint:  ## ruff without fixes
	$(RUFF) check src tests tools

typecheck:  ## strict source, basic tests
	$(PYRIGHT)

gen:  ## generate OpenAPI 3.1 and contract artifacts
	$(PY) tools/gen.py

gen-check:  ## verify generated artifacts have zero drift
	$(PY) tools/gen.py --check

schema-check:  ## validate schemas, OpenAPI 3.1, error catalog, and codegen freshness
	$(PY) tools/schema_check.py

test:  ## run unit and integration tests
	$(PYTEST) -q

check: fmt-check lint typecheck schema-check test  ## run formatting, lint, typecheck, schema-check, and tests

web-check:  ## install, check, and build the web app and verify bundle budgets
	cd web && npm ci --no-audit --no-fund && VITEST_MAX_FORKS=$(WEB_TEST_WORKERS) npm run check && npm run build && npm run budget

web-dev:  ## run the web development server
	cd web && npm run dev

web-build:  ## install locked dependencies and build web/dist
	cd web && npm ci --no-audit --no-fund && npm run build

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
