SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

UV      ?= uv
PY      := $(UV) run --frozen python
PYTEST  := $(UV) run --frozen pytest
RUFF    := $(UV) run --frozen ruff
PYRIGHT := $(UV) run --frozen pyright

.PHONY: help sync fmt fmt-check lint typecheck test gen gen-check schema-check check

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
